"""The language registry: the single place that knows the facts about each language.

Before it existed, "Vietnamese" was spread over the code in dozens of shapes: `vi-VN` for the
voice, `"vi"` for Whisper, a weekday table in the clock, `toLocaleString` in the dashboard, many
ASCII regexes in the safety gates. Adding a language meant touching twenty places, and missing one
broke it without a sound.

**Rule of this module: no code outside it writes `if lang == "vi"`.** Anything you need to know
about a language, ask here. `tests/python/test_lang_registry_invariant.py` scans the code and goes
red when the rule is broken; without that guard the design would rot within months.

Language N+1 is one more entry in `LANGS`, an optional `lexicon/<code>.py`, and
`dashboard/i18n/<code>.json` once the interface is translated. No other file changes."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Tuple

# Language used when nothing is known. Vietnamese on purpose: these are Vietnamese brains, and the
# worst a Vietnamese fallback can do is answer one foreigner in the wrong language, while an
# English fallback would silently switch every current user.
MAC_DINH = 'vi'

# Language of ON-SCREEN text when the device asks for a language this string has no translation
# for. It differs from MAC_DINH on purpose: a Japanese reader can still read an untranslated
# English line, not a Vietnamese one. MAC_DINH stays Vietnamese for the places where nobody is
# looking at a screen (Telegram, background work), because changing it changes current users.
DU_PHONG_GIAO_DIEN = 'en'


@dataclass(frozen=True)
class Lang:
    # Identity. `code` is the short code ("vi"), not a full BCP-47 tag ("vi-VN"); `native` is
    # the language's own name for itself, `english` its English name for logs and docs.
    code: str
    native: str
    english: str
    script: str  # "latin", "hani", "thai", ...
    rtl: bool = False

    # Detection. `stopwords` are function words that score Latin-script text; Vietnamese needs
    # the unaccented spellings too, since people type a lot without accents. `request_words` are
    # the ways a person ASKS for this language, in any language; they back the strongest signal,
    # a direct instruction in the message ("answer in English").
    stopwords: Tuple[str, ...] = ()
    request_words: Tuple[str, ...] = ()

    # Voice. `stt` is the Whisper code, '' lets Whisper detect; `tts` maps provider -> voice.
    stt: str = ''
    tts: Dict[str, str] = field(default_factory=dict)

    # Locale, kept apart from the language itself (spec section 4.6). first_day: 0 is Sunday,
    # 1 Monday; number_locale feeds toLocaleString in the dashboard.
    tz_default: str = 'UTC'
    currency: str = 'USD'
    first_day: int = 0
    number_locale: str = 'en-US'

    # Grammar: whether nouns take a plural form (Vietnamese does not).
    plural: bool = False

    # Prompt text. `nudge` is one sentence written IN this language: strong models do not need
    # it, but small ones (Groq, Ollama Cloud) drift toward the prompt's language, and Naota's
    # prompt is Vietnamese. `weekdays` runs Monday to Sunday, the order of datetime.weekday().
    nudge: str = ''
    weekdays: Tuple[str, ...] = ()
    # Placeholders are exactly {hm} {weekday} {date} {tz}. improvement_trial_dashboard rebuilds
    # this sentence from those four fields and must match the real prompt character for
    # character, and that file is pinned by hash in recorded run evidence, so it cannot change.
    # That is why "yesterday / tomorrow count from {date}" is said in words instead of adding
    # {yesterday} or {tomorrow} fields.
    clock_template: str = ''
    # The sentence naming the language the answer must be written in.
    lang_directive: str = ''


# Vietnamese function words, written with accents.
_VI_ACCENTED = 'và của là không được cho với này những các một có để thì đã sẽ anh em tôi mình'
# The same words without accents: people type like this all the time, and detection misses
# without them.
_VI_PLAIN = 'va cua la khong duoc cho voi nay nhung cac mot co de thi da se anh em toi minh'
# Added after MEASURING: only 13 of 17 real Vietnamese messages were detected, and the misses were
# all short unaccented ones ("gui bao cao qua telegram", "kiem tra ton kho con bao nhieu"). This
# group takes it to 16 of 17 with English unchanged and no European sentence misread.
# Left out ON PURPOSE: "sao"/"nào", whose unaccented "nao" is Portuguese "não" typed without its
# tilde ("eu nao quero o relatorio agora" was measured as Vietnamese because of it); and
# "cần"/"thế", whose unaccented "can"/"the" are English function words, so both sides would score,
# tie, and lose the result.
_VI_MEASURED = (
    'bị bi hôm hom qua còn con cũng cung rất rat đang dang phải phai muốn muon giúp giup khi '
    'nếu neu hoặc hoac mới moi luôn luon nữa nua rồi roi tại tai bởi boi'
)

# English function words, the EVIDENCE `lang.detect` scores with, so they must cover what people
# really type rather than written prose. The first list had 20 words and lacked the ones short
# commands use most (my, from, we, will, show, give...): on 18 common English business questions
# only 5 were recognised, so "show me my revenue" still got a Vietnamese answer. This list
# recognises 17 of 18 and costs Vietnamese nothing.
# Left out ON PURPOSE: English words that equal unaccented Vietnamese ones: to (tô), so (số),
# no (nó), do (đo), it (ít), me (mẹ), an (ăn), in (in), on (ơn), at (át), am (âm), one (ơn).
# They would score English points on unaccented Vietnamese, and a SHORT unaccented Vietnamese
# message hits only one function word, so one such word ties it and loses the result.
# Also only FUNCTION words, no common nouns (week, month, report, total...): nouns cross languages,
# and a trial list holding "week" and "report" read the Dutch "ik wil het rapport van deze week
# zien" as English.
_EN_FUNCTION_WORDS = (
    'the and of is are not for with this that you your have can please what how why when i my '
    'from about all any some more most than then there these those which who where but just '
    'only also get give show make need want was were been will would could should did does '
    'has had we us our they them their his her she each every other into over under between '
    'before after out here now'
)

LANGS: Dict[str, Lang] = {
    'vi': Lang(
        code='vi',
        native='Tiếng Việt',
        english='Vietnamese',
        script='latin',
        stopwords=tuple(f'{_VI_ACCENTED} {_VI_PLAIN} {_VI_MEASURED}'.split()),
        request_words=('tieng viet', 'tiếng việt', 'vietnamese', 'viet ngu', 'việt ngữ'),
        stt='vi',
        # ElevenLabs '' means: keep the multilingual voice the user picked.
        tts={'edge': 'vi-VN-HoaiMyNeural', 'openai': 'alloy', 'elevenlabs': ''},
        tz_default='Asia/Ho_Chi_Minh',
        currency='VND',
        first_day=1,
        number_locale='vi-VN',
        plural=False,
        nudge='Trả lời bằng tiếng Việt.',
        # Capitalised exactly like the old weekday constant of context_compiler, so the
        # Vietnamese clock line stays identical to what it was before this registry.
        weekdays=tuple(
            f'{prefix} {day}'
            for prefix, day in (
                ('Thứ', 'Hai'),
                ('Thứ', 'Ba'),
                ('Thứ', 'Tư'),
                ('Thứ', 'Năm'),
                ('Thứ', 'Sáu'),
                ('Thứ', 'Bảy'),
                ('Chủ', 'Nhật'),
            )
        ),
        clock_template=' '.join(
            (
                'Bây giờ là {hm} {weekday} ngày {date}, giờ {tz}.',
                'Đây là giờ THẬT lúc gửi câu hỏi: dùng thẳng cho hôm nay/bây giờ,',
                'không đoán, không cần gọi tool.',
                'Hôm qua, ngày mai và ngày gửi MCP khi kéo số liệu đều tính từ ngày này.',
            )
        ),
        lang_directive='Tiếng Việt',
    ),
    'en': Lang(
        code='en',
        native='English',
        english='English',
        script='latin',
        stopwords=tuple(_EN_FUNCTION_WORDS.split()),
        request_words=('english', 'tieng anh', 'tiếng anh', 'in english', 'anh ngu', 'anh ngữ'),
        stt='en',
        tts={'edge': 'en-US-AriaNeural', 'openai': 'alloy', 'elevenlabs': ''},
        tz_default='UTC',
        currency='USD',
        first_day=0,
        number_locale='en-US',
        plural=True,
        nudge='Answer in English.',
        weekdays=tuple('Monday Tuesday Wednesday Thursday Friday Saturday Sunday'.split()),
        clock_template=' '.join(
            (
                'It is now {hm} {weekday}, {date}, timezone {tz}.',
                'This is the REAL time when this question was sent:',
                'use it directly for today/now, no guessing, no tool call needed.',
                'Yesterday, tomorrow and dates sent to an MCP for report numbers all count',
                'from this date.',
            )
        ),
        lang_directive='English',
    ),
}


# ---- reply languages (owner decision of 2026-11-15) ----
#
# The owner asked that Naota work and talk in ANY language, as Claude or ChatGPT do: the model
# handles the language and the language setting only drives the interface. So neither Settings
# nor a bot names a reply language any more; the model answers in the language the person writes.
# The table below is for the few spots that still NAME a language on purpose: a voice call (the
# brain only sees the voice model's handoff, so it must be told what the caller spoke), an explicit
# "answer in Japanese" inside a message, and the voice that reads the answer (`/tts/voices`).
#
# `LANGS` is the heavy registry, where a language brings an interface dictionary, a safety-gate
# lexicon, a clock sentence and weekday names. A reply language needs far less: a code, its names
# and one sentence in itself. Hence this light table, where an addition costs nothing anywhere
# else. Every language in `LANGS` is a reply language too (`_REPLY` merges both).
#
# `nudge` is written in the language itself, as in `Lang.nudge`, because small models follow the
# prompt's language. Only languages whose sentence is certain appear; any other language still
# works by following the person, it just cannot be named here.


@dataclass(frozen=True)
class ReplyLang:
    code: str  # the lowercase key: "ja", "zh-tw"
    english: str  # "Japanese"
    native: str  # "日本語", what the pickers show
    nudge: str  # "日本語で答えてください。"
    edge: str = ''  # Edge TTS locale prefix ("ja-JP") used for the voice list


# Rows of (code, English name, native name, nudge, Edge locale).
_CATALOG: Tuple[ReplyLang, ...] = tuple(
    ReplyLang(*row)
    for row in (
        ('zh', 'Chinese (Simplified)', '简体中文', '请用简体中文回答。', 'zh-CN'),
        ('zh-tw', 'Chinese (Traditional)', '繁體中文', '請用繁體中文回答。', 'zh-TW'),
        ('ja', 'Japanese', '日本語', '日本語で答えてください。', 'ja-JP'),
        ('ko', 'Korean', '한국어', '한국어로 답해 주세요.', 'ko-KR'),
        ('th', 'Thai', 'ภาษาไทย', 'กรุณาตอบเป็นภาษาไทย', 'th-TH'),
        ('id', 'Indonesian', 'Bahasa Indonesia', 'Jawab dalam bahasa Indonesia.', 'id-ID'),
        ('ms', 'Malay', 'Bahasa Melayu', 'Jawab dalam bahasa Melayu.', 'ms-MY'),
        ('tl', 'Filipino', 'Filipino', 'Sumagot sa Filipino.', 'fil-PH'),
        ('km', 'Khmer', 'ភាសាខ្មែរ', 'សូមឆ្លើយជាភាសាខ្មែរ។', 'km-KH'),
        ('lo', 'Lao', 'ພາສາລາວ', 'ກະລຸນາຕອບເປັນພາສາລາວ', 'lo-LA'),
        ('hi', 'Hindi', 'हिन्दी', 'कृपया हिन्दी में उत्तर दें।', 'hi-IN'),
        ('bn', 'Bengali', 'বাংলা', 'বাংলায় উত্তর দিন।', 'bn-BD'),
        ('ar', 'Arabic', 'العربية', 'يرجى الرد باللغة العربية.', 'ar-SA'),
        ('he', 'Hebrew', 'עברית', 'ענה בעברית.', 'he-IL'),
        ('fa', 'Persian', 'فارسی', 'لطفاً به فارسی پاسخ دهید.', 'fa-IR'),
        ('tr', 'Turkish', 'Türkçe', 'Lütfen Türkçe cevap ver.', 'tr-TR'),
        ('ru', 'Russian', 'Русский', 'Отвечай на русском языке.', 'ru-RU'),
        ('uk', 'Ukrainian', 'Українська', 'Відповідай українською мовою.', 'uk-UA'),
        ('pl', 'Polish', 'Polski', 'Odpowiadaj po polsku.', 'pl-PL'),
        ('cs', 'Czech', 'Čeština', 'Odpovídej česky.', 'cs-CZ'),
        ('de', 'German', 'Deutsch', 'Antworte auf Deutsch.', 'de-DE'),
        ('nl', 'Dutch', 'Nederlands', 'Antwoord in het Nederlands.', 'nl-NL'),
        ('fr', 'French', 'Français', 'Réponds en français.', 'fr-FR'),
        ('es', 'Spanish', 'Español', 'Responde en español.', 'es-ES'),
        ('pt', 'Portuguese', 'Português', 'Responda em português.', 'pt-BR'),
        ('it', 'Italian', 'Italiano', 'Rispondi in italiano.', 'it-IT'),
        ('sv', 'Swedish', 'Svenska', 'Svara på svenska.', 'sv-SE'),
        ('da', 'Danish', 'Dansk', 'Svar på dansk.', 'da-DK'),
        ('no', 'Norwegian', 'Norsk', 'Svar på norsk.', 'nb-NO'),
        ('fi', 'Finnish', 'Suomi', 'Vastaa suomeksi.', 'fi-FI'),
        ('el', 'Greek', 'Ελληνικά', 'Απάντησε στα ελληνικά.', 'el-GR'),
        ('hu', 'Hungarian', 'Magyar', 'Válaszolj magyarul.', 'hu-HU'),
        ('ro', 'Romanian', 'Română', 'Răspunde în limba română.', 'ro-RO'),
    )
)

# Other spellings people and browsers use for a language listed above.
_REPLY_ALIASES = dict(
    (spelling, target)
    for target, spellings in (
        ('zh', ('zh-cn', 'zh-hans', 'zh-sg')),
        ('zh-tw', ('zh-hant', 'zh-hk', 'zh-mo')),
        ('tl', ('fil',)),
        ('no', ('nb', 'nn')),
        ('he', ('iw',)),
    )
    for spelling in spellings
)


def _edge_prefix(voice: str) -> str:
    # "vi-VN-HoaiMyNeural" -> "vi-VN"
    return '-'.join(voice.split('-')[:2]) if voice else ''


def _reply_table() -> Dict[str, ReplyLang]:
    table: Dict[str, ReplyLang] = {
        full.code: ReplyLang(
            full.code,
            full.english,
            full.native,
            full.nudge,
            _edge_prefix(full.tts.get('edge') or ''),
        )
        for full in LANGS.values()
    }
    for light in _CATALOG:
        table.setdefault(light.code, light)
    return table


_REPLY: Dict[str, ReplyLang] = _reply_table()


def _normalised_tag(code) -> str:
    return str(code or '').strip().lower().replace('_', '-')


def reply_code(code: str) -> str:
    """Reply-language code ("ja", "zh-tw") for any spelling ("ja-JP", "zh_Hant", "FIL"); '' when
    the language is unknown.

    Broader than `chuan_hoa`, which only knows languages with a full registry entry. Use this
    where someone NAMES the language Naota should answer in, and `chuan_hoa` for the interface."""
    tag = _normalised_tag(code)
    if not tag or tag in _REPLY:
        return tag
    pieces = tag.split('-')
    for candidate in (tag, '-'.join(pieces[:2]), pieces[0]):
        alias = _REPLY_ALIASES.get(candidate)
        if alias is not None:
            return alias
        if candidate in _REPLY:
            return candidate
    return ''


def reply_info(code: str) -> ReplyLang:
    """Names and nudge of a reply language. An unknown code gets the default language, never an
    error."""
    known = _REPLY.get(reply_code(code))
    return known if known else _REPLY[MAC_DINH]


def reply_codes() -> Tuple[str, ...]:
    return tuple(_REPLY)


def chuan_hoa(code: str) -> str:
    """Base code of a fully registered language: "vi-VN" -> "vi", "EN_us" -> "en", junk -> ''.

    Returns '' rather than MAC_DINH when the code is not recognised, on purpose: callers must
    tell "the user picked nothing" apart from "the user picked Vietnamese", because
    `lang.resolve()` takes a different branch for each."""
    tag = _normalised_tag(code)
    base = tag.split('-')[0] if tag else ''
    return base if base in LANGS else ''


def get(code: str) -> Lang:
    """A usable Lang for any input; it never raises and never returns None.

    Prompts and voices sit on the hot path of every chat turn. A KeyError here would kill a
    whole reply just because someone stored a mistyped language code in settings."""
    registered = chuan_hoa(code)
    if not registered and reply_code(code):
        # A reply language with no full entry ("ja", "fr", since 2026-11-15) borrows the English
        # clock line, weekday names and skill descriptions, which its reader is much likelier to
        # understand than Vietnamese. Before this, a Japanese pin got a Vietnamese clock and voice.
        registered = DU_PHONG_GIAO_DIEN
    return LANGS.get(registered or MAC_DINH, LANGS[MAC_DINH])


def chon_ban_dich(code: str, ban: dict) -> str:
    """Pick the text for language `code` out of `{"vi": ..., "en": ...}`.

    Preference: that language, then DU_PHONG_GIAO_DIEN, then MAC_DINH, then any non-empty
    version. It never returns '' while some version has text: words in the wrong language beat
    an empty box on screen."""
    wanted = chuan_hoa(code)
    for key in (wanted, DU_PHONG_GIAO_DIEN, MAC_DINH):
        text = ban.get(key) if key else None
        if text:
            return text
    for text in ban.values():
        if text:
            return text
    return ''


def ma_list() -> Tuple[str, ...]:
    return tuple(LANGS)


def duoc_ho_tro(code: str) -> bool:
    return chuan_hoa(code) != ''


def cho_giao_dien() -> list:
    """Entries for the dashboard's language picker. The dashboard does not keep its own list,
    otherwise adding a language would again mean editing two places."""
    return [dict(ma=entry.code, ten=entry.native, ten_en=entry.english) for entry in LANGS.values()]


_DICTIONARY_FILE = re.compile(r'^[a-z]{2,3}(-[a-z0-9]{2,8})?$')
# code -> (file mtime in ns, display name)
_DICTIONARY_NAMES: dict = {}


def _dictionary_name(path: Path, code: str) -> str:
    """Display name of a dictionary file, cached until the file's mtime changes."""
    stamp = path.stat().st_mtime_ns
    cached = _DICTIONARY_NAMES.get(code)
    if cached and cached[0] == stamp:
        return cached[1]
    data = json.loads(path.read_text(encoding='utf-8'))
    if isinstance(data, dict):
        label = str((data or {}).get('_meta.name') or code)
    else:
        label = code
    _DICTIONARY_NAMES[code] = (stamp, label[:40])
    return label[:40]


def dashboard_only_languages(i18n_dir) -> list:
    """Dashboard dictionaries for languages this registry does NOT know.

    A community translation may be nothing more than `dashboard/i18n/<code>.json` (CONTRIBUTING.md,
    Translations, item 2). The dashboard uses it for that browser language while the server, voice
    and prompts stay in vi/en, but the language pickers must still offer it, or a reader who moved
    to English could never move back. Same shape as `cho_giao_dien` plus `chi_giao_dien: True`, so
    the dashboard stores English on the server for it. The name is the file's own `_meta.name`.
    Cached per file mtime because GET /settings calls this often."""
    entries = []
    try:
        dictionaries = sorted(Path(i18n_dir).glob('*.json'))
    except OSError:
        return entries
    for path in dictionaries:
        code = path.stem.lower()
        if code in LANGS or not _DICTIONARY_FILE.match(code):
            continue
        try:
            label = _dictionary_name(path, code)
        except (OSError, ValueError):
            # A broken file is not offered; the dashboard's loader skips it as well.
            continue
        entries.append(dict(ma=code, ten=label, ten_en=label, chi_giao_dien=True))
    return entries


def giong_tts(code: str, provider: str) -> str:
    """Voice for a (language, provider) pair; '' leaves the choice to the provider.

    ElevenLabs gets '' on purpose: its voice is the one the user picked and reads every language
    the model speaks (Flash v2.5 includes Vietnamese, see tts_eleven.py), so forcing a voice per
    language there would undo the user's choice without helping."""
    voices = get(code).tts
    return voices.get(str(provider or ''), '')
