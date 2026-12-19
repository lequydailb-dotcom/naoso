"""Correct MISHEARD words from context before a spoken sentence reaches the brain.

Why: owners mix Vietnamese and English, and speech recognition (the browser's Web Speech as well
as Whisper) writes unfamiliar names as similar-sounding words: "Naota" becomes "Nauta", "Nota" or
"Nau ta", and tool or project names fare no better. The brain then answers the literal word
("who is Nauta?"), which sounds silly. It cannot be fixed inside the recogniser: Web Speech takes
no custom dictionary and Whisper takes only a hint.

Three layers that support each other:
  1. `goi_y_whisper` puts the vocabulary into Whisper's `prompt` parameter so it prefers those
     spellings (hotwords). Groq Whisper only; Web Speech has nothing similar.
  2. `sua` does FUZZY matching BY SOUND. Every word (or pair of words, because "Naota" is often
     split into "Nau ta") is reduced to a sound key (no tone marks, sounds the recogniser mixes
     up merged: j/gi/d/z, v/w, final s/t/d) and compared with the key of each vocabulary term.
     A near-perfect match is replaced anywhere; a moderate match only where the word stands in a
     CALLING position (start of the sentence, before "ơi", after "hey"...), because that is
     where people address the assistant rather than talk about someone else.
  3. The voice brain is told (voice_brain.SYSTEM_PROMPT) that the text comes from speech
     recognition and must be read in context. The cases layer 2 skips on purpose (see
     `_THIRD_PERSON`) rely on that.

Limits layer 2 must keep so it never corrects at random:
  - NOTHING TO FIX MEANS THE TEXT COMES BACK UNCHANGED (same rule as stt.loc_ao_giac): the
    output is stitched from the original pieces, never split and re-joined with spaces.
  - A word after "cho", "với", "của"... talks about a THIRD PERSON ("nhắn cho Nota là...") and
    is left alone even on a perfect sound match. Missing one call is better than renaming the
    owner's friend after the assistant.
  - A matching word followed by another CAPITALISED word ("Nota Bene") is a two-word proper
    name and is left alone.
  - Correcting twice gives the same string (idempotent): a sentence may pass through here twice
    (the /stt endpoint, then the WebSocket).

This module reads no settings: text and vocabulary in, text out. `vocabulary(cfg)` below only
extracts the vocabulary from settings for callers, so the three listening entry points (dashboard
mic, Telegram, Zalo) share one list.
"""

import difflib
import re
import unicodedata

# The assistant's name is always there. Owners add their own terms in settings
# `voice.hotwords` (one string, separated by commas or new lines).
BASE_VOCABULARY = ("Naota",)
# AI and product names that are often misheard; they go into the CORRECTION layer too, not only
# into Whisper's hint. Each must sound different from the others or the layer would swap them:
# both "Groq" and "Grok" are listed, so "Groq" stays as said and only "Grox" becomes "Grok".
AI_TERMS = (
    'Groq',
    'Grok',
    'Claude',
    'ChatGPT',
    'Gemini',
    'OpenAI',
    'OpenRouter',
    'DeepSeek',
    'Ollama',
    'Whisper',
    'Codex',
    'Antigravity',
    'Anthropic',
    'Telegram',
)
# Whisper only looks at roughly the last 224 tokens of its prompt; more terms are wasted.
MAX_VOCABULARY = 60
# At most this many adjacent syllables are joined into one candidate ("Nau ta", "Open Router").
_MAX_JOIN = 3
# Length cap of the prompt sent to Whisper (stt.groq_nghe cuts at the same size).
MAX_GOI_Y = 600

# English words Vietnamese speakers drop into sentences. They only PRIME Whisper and never enter
# the fuzzy layer, where a dozen everyday words would mangle Vietnamese. Whisper is forced to
# language=vi and writes "GitHub Actions" as "huyết áp Action"; a prompt with a few correctly
# spelled English words is the precedent that keeps English spelling, even for unlisted words.
TU_TIENG_ANH_MOI = (
    'GitHub',
    'GitHub Actions',
    'commit',
    'push',
    'pull request',
    'merge',
    'deploy',
    'server',
    'VPS',
    'API',
    'API key',
    'MCP',
    'workflow',
    'agent',
    'skill',
    'dashboard',
    'prompt',
    'model',
    'token',
    'bug',
    'log',
    'Claude Code',
    'Codex',
    'Facebook Ads',
    'landing page',
    # AI products the owner names all the time; "ChatGPT" used to come out as "chắc gpt".
    'ChatGPT',
    'OpenAI',
    'Claude',
    'Gemini',
    'Grok',
    'OpenRouter',
    'Antigravity',
    'Telegram',
    'Zalo',
    'livestream',
    'inbox',
    'content',
    'marketing',
    'email',
)

# From this similarity up the word is replaced anywhere (in practice: identical sound keys).
_ANYWHERE_SCORE = 0.95
# From this similarity up the word is replaced only in a calling position.
_CALLING_SCORE = 0.8
# Sound keys shorter than this are only replaced on an EXACT key match: "đặt" (dat) against
# "davit" already scores 0.75, enough to eat the last word of an ordinary command.
KHOA_MIN_MO = 4

# Words that come BEFORE a calling position: "hey NAOSO", "ok NAOSO", "này NAOSO", "cảm ơn NAOSO".
_OPENERS = frozenset(
    'hey hi hello ok okay alo alô này ê ơi à ừ ờ ừm um rồi thôi nào chào ơn xin cám cảm thanks '
    'thank'.split()
)
# Words that come AFTER a calling position: "NAOSO ơi", "NAOSO à", "NAOSO này".
_CALL_ENDINGS = frozenset('ơi à ạ nhé nha này ei ê hey'.split())
# A word before the match that shows the sentence is ABOUT someone, not calling the assistant.
_THIRD_PERSON = frozenset(
    'cho với của gặp tên ông bà chú cô bác cậu mợ dì thằng con '
    'to with for from named mr mrs ms miss'.split()
)
# Sentence boundaries inside the gap between two words.
_BOUNDARY = re.compile(r'[.!?…\n,;:()\[\]"“”]')
# One syllable: letters only (no digits), optionally with an inner apostrophe.
_SYLLABLE = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)?", re.U)
# Hotwords are spelling hints, never permission to change a command or an amount.
PROTECTED_WORDS = frozenset(
    """
không chẳng chưa đừng chớ dừng hủy huỷ bật tắt mở đóng xóa xoá gửi chuyển
thêm bớt tăng giảm mua bán đặt đọc ghi lưu sửa xong chỉ trừ trước sau
một hai ba bốn tư năm sáu bảy tám chín mười mươi trăm nghìn ngàn triệu tỷ
no not never don't stop cancel enable disable open close delete send transfer
one two three four five six seven eight nine ten hundred thousand million
""".split()
)
# Everyday Vietnamese function words, compared WITH tone marks (2026-11-13). A group of two or
# three syllables containing one is ordinary speech far more often than a misheard name: "đã
# viết" nearly has the sound key of "Naota" and "cần và" exactly that of "Canva", so "rồi đã viết
# xong" turned into "rồi NAOSO xong". Such a group is only taken when it is already spelled like
# the term; the rewrite model, which sees the whole sentence, decides the rest. A single syllable
# ("David") is never held back by this list.
COMMON_WORDS = frozenset(
    """
đã sẽ đang vì và cần có là mà thì để khi nếu như nhưng hay hoặc cũng rất lại còn vẫn đều được bị phải nên muốn
biết làm đi đến ra vào lên xuống về ở trong ngoài trên dưới đó kia ấy đây thế vậy gì sao ai tôi anh em mình chị
bạn nó họ các những cái việc người
""".split()
)
# Context blocks the dashboard puts BEFORE the spoken words: the open file (FILE ĐANG MỞ) and then
# the UI context (NGỮ CẢNH GIAO DIỆN). Neither is speech. Only the second used to be recognised, so
# with a file open the FILE block counted as speech, the NAOTA_NGHE line (speech only) looked
# truncated, and the whole turn quietly fell back to the main brain.
_UI_CONTEXT = re.compile(
    r'\A(?:\s*\[(?:FILE ĐANG MỞ trong trình sửa của NAOSO:|NGỮ CẢNH GIAO DIỆN:)[^\]]*\]\s*)+'
)
# Speech can contain literal identifiers: never rewrite pieces of paths, URLs or e-mail addresses.
VERBATIM = re.compile(r'\S*(?:[/\\@:_]|\w\.\w)\S*')


def split_ui_context(text):
    """Split off the exact dashboard prefix; returns (prefix, spoken words)."""
    whole = str(text or '')
    found = _UI_CONTEXT.match(whole)
    if not found:
        return '', whole
    cut = found.end()
    return whole[:cut], whole[cut:]


# Sounds the recogniser confuses, merged IN ORDER: letter pairs first, then single letters.
_PAIR_MERGES = (
    ('gi', 'd'),
    ('ph', 'f'),
    ('th', 't'),
    ('tr', 'c'),
    ('ch', 'c'),
    ('kh', 'k'),
    ('ng', 'n'),
    ('nh', 'n'),
    ('qu', 'k'),
    ('gh', 'g'),
    ('ck', 'k'),
    ('sh', 's'),
    ('ee', 'i'),
    ('ea', 'i'),
    ('oo', 'u'),
    ('ay', 'e'),
    ('ai', 'e'),
    ('ey', 'e'),
)
_LETTER_MERGES = str.maketrans(
    {'j': 'd', 'z': 'd', 'w': 'v', 'c': 'k', 'q': 'k', 'x': 's', 'y': 'i', 'h': ''}
)
# Final stops and fricatives the recogniser swaps for one another (-s/-t/-d).
_STOP_ENDING = re.compile(r'[tdskpc]+$')
# An r before a consonant (or at the end) is silent: "carts" sounds like "cats".
_SILENT_R = re.compile(r'r(?=[^aeiou]|$)')
_REPEATS = re.compile(r'(.)\1+')
_NON_LETTER = re.compile(r'[^a-z]')


def bo_dau(s: str) -> str:
    """Lowercase and strip Vietnamese tone marks. NFD cannot split "đ", so it is mapped by hand."""
    decomposed = unicodedata.normalize('NFD', str(s or '').lower())
    bare = ''.join(ch for ch in decomposed if unicodedata.category(ch) != 'Mn')
    return bare.replace('đ', 'd')


def khoa_am(tu: str) -> str:
    """Sound key of a word (or a joined group) for fuzzy comparison.

    NAOSO, Naôta and Na ô ta all give "naota"; Nauta and Nau ta both give "nauta".
    """
    key = _NON_LETTER.sub('', bo_dau(tu))
    if not key:
        return ''
    for pair, merged in _PAIR_MERGES:
        key = key.replace(pair, merged)
    key = _SILENT_R.sub('', key.translate(_LETTER_MERGES))
    key = _REPEATS.sub(r'\1', key)
    return _STOP_ENDING.sub('t', key)


def do_giong(a: str, b: str) -> float:
    if not (a and b):
        return 0.0
    return 1.0 if a == b else difflib.SequenceMatcher(None, a, b).ratio()


def similar_from(a: str, b: str, floor: float) -> float:
    """do_giong(a, b) when it reaches floor, else 0.0, without always paying for the full match.

    `sua` only asks "is this at least 0.8 alike", and almost every pair it tries is far off.
    difflib's two cheap upper bounds (lengths, then shared letters) settle those, so the costly
    matcher runs only for pairs that can pass. Measured 2026-11-13 with 90 terms: an 80-word
    dictation went from 3.5 s to 0.01 s and a 400-word one from 17.8 s to 0.04 s; the old loop
    also blocked every other request meanwhile.
    """
    if not (a and b):
        return 0.0
    if a == b:
        return 1.0
    total = len(a) + len(b)
    if 2.0 * min(len(a), len(b)) / total < floor:
        return 0.0
    matcher = difflib.SequenceMatcher(None, a, b)
    if matcher.quick_ratio() < floor:
        return 0.0
    score = matcher.ratio()
    return score if score >= floor else 0.0


def _merge_unique(base, extra) -> list:
    """base followed by the items of extra not already present (case-insensitive)."""
    merged = list(base)
    seen = {item.lower() for item in merged}
    for item in extra:
        folded = item.lower()
        if folded not in seen:
            seen.add(folded)
            merged.append(item)
    return merged


def split_vocabulary(chuoi) -> list:
    """Turn the settings field into terms: order kept, duplicates (ignoring case) dropped."""
    cleaned = []
    for piece in re.split(r'[,\n;]+', str(chuoi or '')):
        term = ' '.join(piece.split())
        if term and len(term) <= 40:
            cleaned.append(term)
    return _merge_unique([], cleaned)


def vocabulary(cfg: dict) -> list:
    """The active vocabulary: the assistant's name plus the owner's `voice.hotwords`."""
    voice = (cfg or {}).get('voice') or {}
    combined = _merge_unique(BASE_VOCABULARY, split_vocabulary(voice.get('hotwords')))
    return combined[:MAX_VOCABULARY]



def fix_vocabulary(cfg: dict) -> list:
    """Vocabulary for the RULE-BASED correction: `vocabulary` plus AI_TERMS.

    Kept apart from `vocabulary` because that list also primes Whisper, which keeps only the END
    of its prompt: AI terms there would push the owner's own words (Pancake, Webcake) away from
    the audio.
    """
    combined = _merge_unique(vocabulary(cfg), AI_TERMS)
    return combined[: MAX_VOCABULARY + len(AI_TERMS)]


def goi_y_whisper(tv, ky_thuat=TU_TIENG_ANH_MOI) -> str:
    """Whisper's `prompt` parameter: the names separated by commas and closed by a full stop.

    Whisper treats the prompt as the text before the recording and imitates its spelling, so a
    name only has to appear. It is deliberately NOT a sentence ("Talking to NAOSO"): on silence
    Whisper tends to transcribe the prompt sentence itself.

    `ky_thuat` (default TU_TIENG_ANH_MOI) comes BEFORE the vocabulary: Whisper keeps the end of
    the prompt, so the owner's terms must sit next to the audio, and trimming drops the shared
    priming words first.
    """
    own = [term for term in (tv or []) if term]
    taken = {term.lower() for term in own}
    priming = [word for word in (ky_thuat or ()) if word and word.lower() not in taken]

    def too_long(items):
        return len(', '.join(items)) + 1 > MAX_GOI_Y

    while priming and too_long(priming + own):
        priming.pop()
    # Still too long: drop from the FRONT, the end is next to the audio (stt keeps the end too).
    while not priming and len(own) > 1 and too_long(own):
        del own[0]
    everything = priming + own
    if not everything:
        return ''
    return ', '.join(everything) + '.'


_OPENER_KEYS = frozenset(bo_dau(word) for word in _OPENERS)
_FILLER_KEYS = frozenset(bo_dau(word) for word in _OPENERS | _CALL_ENDINGS | _THIRD_PERSON)


def _joined_span(toks, start, count, text):
    """The text of count adjacent syllables from start, or None unless only spaces separate them."""
    last = start + count - 1
    if last >= len(toks):
        return None
    for k in range(start, last):
        if not text[toks[k].end() : toks[k + 1].start()].isspace():
            return None
    return text[toks[start].start() : toks[last].end()]


def _in_calling_position(toks, start, count, text) -> bool:
    end_of_match = toks[start + count - 1].end()
    if start > 0 and bo_dau(toks[start - 1].group(0)) in _OPENER_KEYS:
        return True
    if start + count >= len(toks):
        return _BOUNDARY.search(text[end_of_match:]) is not None
    following = toks[start + count]
    if _BOUNDARY.search(text[end_of_match : following.start()]):
        return True
    return following.group(0).lower() in _CALL_ENDINGS


def _about_third_person(toks, start, text) -> bool:
    if start == 0:
        return False
    before = toks[start - 1]
    if _BOUNDARY.search(text[before.end() : toks[start].start()]):
        return False
    return before.group(0).lower() in _THIRD_PERSON


def _two_word_name(toks, start, count, text, term) -> bool:
    """ "Nota Bene": a capitalised word follows, joined by spaces, and the term is one word."""
    after = start + count
    if ' ' in term or after >= len(toks):
        return False
    following = toks[after]
    if not text[toks[after - 1].end() : following.start()].isspace():
        return False
    word = following.group(0)
    return word[:1].isupper() and word.lower() not in _CALL_ENDINGS


# KNOWN mishearings, fixed by spelling without any sound comparison: the full product name
# NAOSO is often heard as "Nauta OS" or "Nota OS".
KNOWN_MISHEARINGS = (('Nauta OS', 'NAOTA'), ('Nota OS', 'NAOTA'))
_KNOWN_PATTERNS = [
    (re.compile(rf'(?<!\w){re.escape(heard)}(?!\w)', re.IGNORECASE), meant)
    for heard, meant in KNOWN_MISHEARINGS
]


def fix_known_mishearings(text) -> str:
    fixed = str(text or '')
    for pattern, meant in _KNOWN_PATTERNS:
        fixed = pattern.sub(meant, fixed)
    return fixed


class _Sentence:
    """One utterance split into syllables, with the per-syllable facts the matcher needs."""

    def __init__(self, text, terms):
        self.text = text
        self.terms = terms
        self.toks = list(_SYLLABLE.finditer(text))
        self.verbatim = [(m.start(), m.end()) for m in VERBATIM.finditer(text)]
        words = [tok.group(0) for tok in self.toks]
        self.words = words
        lowered = [word.lower() for word in words]
        self.filler = [bo_dau(word) in _FILLER_KEYS for word in words]
        self.protected = [word in PROTECTED_WORDS for word in lowered]
        self.common = [unicodedata.normalize('NFC', word) in COMMON_WORDS for word in lowered]
        self.squashed_terms = [''.join(term.lower().split()) for term, _, _ in terms]
        self._single_scores = {}

    def single_score(self, j):
        """Best score of syllable j ON ITS OWN against the vocabulary (0 below the calling bar)."""
        cached = self._single_scores.get(j)
        if cached is None:
            key = khoa_am(self.words[j])
            cached = 0.0
            if len(key) >= 3:
                scores = (similar_from(key, k, _CALLING_SCORE) for _, k, _ in self.terms)
                cached = max(scores, default=0.0)
            self._single_scores[j] = cached
        return cached

    def overlaps_verbatim(self, start, count):
        lo, hi = self.toks[start].start(), self.toks[start + count - 1].end()
        return any(a < hi and b > lo for a, b in self.verbatim)

    def best_match(self, start):
        """Best (score, count, term, heard) of all groups starting at start, or None.

        Every group length is scored and the CLOSEST wins (a tie goes to the shorter group).
        Taking the first hit while trying long groups first is wrong: "hey Nau ta" as three
        syllables scores 0.91 and would beat "Nau ta" at 1.0, swallowing "hey" into the name.
        Candidates below the calling bar can never be taken, so similar_from skips scoring them.
        """
        best = None
        for count in range(1, min(_MAX_JOIN, len(self.toks) - start) + 1):
            heard = _joined_span(self.toks, start, count, self.text)
            if heard is None:
                break
            if self.overlaps_verbatim(start, count):
                continue
            key = khoa_am(heard)
            if len(key) < 3:
                continue
            span = range(start, start + count)
            # A group may not contain a filler ("hey", "ơi", "cho").
            if count > 1 and any(self.filler[j] for j in span):
                continue
            heard_lower = heard.lower()
            heard_squashed = ''.join(heard_lower.split())
            # A command or number word, or (in a group) an everyday word: such a candidate is
            # only accepted when it is already spelled like the term.
            held = any(self.protected[j] for j in span)
            held = held or (count > 1 and any(self.common[j] for j in span))
            for (term, term_key, term_words), squashed in zip(self.terms, self.squashed_terms):
                if held and heard_squashed != squashed:
                    continue
                # Never join more syllables than the term has (+1 for a split-up word).
                if count > term_words + 1:
                    continue
                exact = heard_lower == term.lower()
                score = 1.0 if exact else similar_from(key, term_key, _CALLING_SCORE)
                if score < _CALLING_SCORE or (score < 1.0 and len(key) < KHOA_MIN_MO):
                    continue
                # No single syllable of the group may match better than the whole group:
                # "ơn Nauta" loses to "Nauta".
                if count > 1 and any(self.single_score(j) >= score for j in span):
                    continue
                # On a tie (two terms with one sound key, like Groq and Grok) prefer the term
                # spelled exactly as it was heard.
                if best is None or score > best[0]:
                    best = (score, count, term, heard)
                elif score == best[0] and exact and best[2].lower() != heard_lower:
                    best = (score, count, term, heard)
        return best

    def keep_as_heard(self, start, count, score, term):
        if _about_third_person(self.toks, start, self.text):
            return True
        if _two_word_name(self.toks, start, count, self.text, term):
            return True
        return score < _ANYWHERE_SCORE and not _in_calling_position(
            self.toks, start, count, self.text
        )


def sua(text, tv) -> str:
    """Replace misheard words with terms from the vocabulary tv; unchanged when nothing fits."""
    current = fix_known_mishearings(text)
    prefix, speech = split_ui_context(current)
    if prefix:
        return prefix + sua(speech, tv)
    terms = [
        (term, khoa_am(term), len(term.split())) for term in (tv or []) if term and khoa_am(term)
    ]
    if not current or not terms:
        return current
    sentence = _Sentence(current, terms)
    toks = sentence.toks
    if not toks:
        return current
    pieces = []
    copied_to = 0
    changed = False
    i = 0
    while i < len(toks):
        found = sentence.best_match(i)
        if found is None:
            i += 1
            continue
        score, count, term, heard = found
        if heard.lower() == term.lower():
            # Already right: skip the whole group so no syllable inside it gets "fixed".
            i += count
            continue
        if sentence.keep_as_heard(i, count, score, term):
            i += 1
            continue
        pieces.append(current[copied_to : toks[i].start()])
        pieces.append(term)
        copied_to = toks[i + count - 1].end()
        changed = True
        i += count
    if not changed:
        return current
    pieces.append(current[copied_to:])
    return ''.join(pieces)
