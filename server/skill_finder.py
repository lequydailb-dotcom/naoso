"""Pick the skills a request needs by reading each skill's full text, whatever the language.

The old prompt listed skills with descriptions clipped at 150 characters and dropped everything past
about twenty: one brain with 44 skills showed 21, and the other 23 could only be loaded by a model
that already knew their names. Searching did not rescue them, since the search tool held a single
`naota_use_skill` entry whose description was that same clipped list. Skills are now reached in
four ways:

  1. The system prompt names all of them, slug only and grouped
     (`main_prompt_rendering.render_skill_router`). It never changes between turns, so the
     provider's prompt cache keeps it.
  2. Every turn the skills are ranked against the request and the latest turns, and the few that
     fit are put at the head of the turn with their full description (`turn_block`). When nothing
     fits, nothing is added, so a plain question is cheaper than with the old list.
  3. On request: `naota_search_tools`, `naota_use_skill(find=...)` and `find_skills()` in
     `naota_code` all query this index (`search`).
  4. Learning (`note_suggested`, `note_load`): when a request ends with a skill the suggestions did
     not include, the request is stored for that skill so the same wording finds it next time; a
     skill that keeps being suggested and never loaded loses a little weight.

Ranking happens here rather than letting the model write code over the list, because the hard part
is noticing a skill exists at all, and nobody searches for what they do not know about. A ranking
that costs no extra round and shows the model a few candidates to judge works better and costs
less than a search round; search remains for whatever the ranking misses.

A skill is indexed by its slug and name (the strongest signals), its full description, the "When to
use" part of its body, its headings, its group and the requests learned for it. Scoring is BM25,
plus tool_finder's concept table (so a Vietnamese request reaches an English description), word
pairs for phrases ("cham soc", "khach hang"), and character pairs for scripts written without
spaces (section_select.words). Scores are expressed in "one word that only this skill has", which
keeps the same thresholds meaningful for three skills or three hundred.

Nothing here raises into a chat turn: a broken skill file, a damaged sidecar or an unreadable brain
just means no suggestion.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import tempfile
import threading
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path

import section_select
import skill_router
import tool_finder

# ---- Tuning ------------------------------------------------------------------------------------
# Measured with tools/skill_routing_bench.py on two sets: the synthetic 44-skill brain of
# tests/fixtures/skill_routing_cases.json (62 requests) and a private set of 58 mostly English
# skills asked about in Vietnamese (50 requests). Among requests that have a right skill, it is
# suggested 96% and 95% of the time (old router list: 53% and 23%; old Phase 8 selector: 64% and
# 30%). Requests that no skill fits got a suggestion 2 times in 8 and 0 times in 8, and a wrong body
# was preloaded once in 112 requests.
SUGGEST_MAX = 3  # suggestions per turn
SUGGEST_CHARS = 3600  # size budget of the whole suggestions block
SUGGEST_MIN_UNITS = 2.5  # roughly two rare words, or one rare phrase
# Share of the request's (idf-weighted) meaning a skill must cover. Long requests are mostly about
# their content, so this stays low and the score decides.
SUGGEST_MIN_COVERAGE = 0.15
SUGGEST_RELATIVE = 0.3  # later suggestions need at least this share of the first one's score
LOAD_MIN_UNITS = 5.0  # sure enough to preload the body unasked (Phase 8 lazy skill)
LOAD_MIN_COVERAGE = 0.5
LOAD_MARGIN = 1.35  # ...and this far ahead of the second best of ALL skills
SEARCH_MIN_UNITS = 1.0  # an explicit search may show weaker hits: the model asked for them
RECENT_WEIGHTS = (0.4, 0.25)  # earlier user messages, newest first; this one weighs 1.0

_BM25_K1 = 1.2
_BM25_B = 0.75
_NAME_BONUS = 2.0  # flat extra for a word of the slug or name, as in tool_finder
_DESCRIPTION_WEIGHT = 1.0
_WHEN_WEIGHT = 0.8
_LEARNED_WEIGHT = 1.0
_GROUP_WEIGHT = 0.6
_HEADING_WEIGHT = 0.3
_BODY_READ_BYTES = 65536  # how much of a SKILL.md is read for indexing
_WHEN_CHARS = 1500  # how much of its "When to use" section is indexed
_HEADINGS_KEPT = 40

# Folded titles that open a "when to use this skill" section, one entry per language.
_WHEN_PHRASES = (
    'when to use|use when|when should|triggers?',
    'khi nao dung|dung khi nao|khi nao kich hoat|kich hoat khi',
    'cuando usar',
    'quando usar',
    'quand utiliser',
    'wann verwenden|wann nutzen',
    'когда использовать',
    'kapan menggunakan|kapan digunakan',
)
_WHEN_TITLE = re.compile(r'\b(' + '|'.join(_WHEN_PHRASES) + r')\b')
_CODE_FENCE = re.compile(r'^\s{0,3}(`{3,}|~{3,})')
_MARKDOWN_HEADING = re.compile(r'^(#{1,6})\s+(.*?)\s*#*\s*$')
_SPACES = re.compile(r'\s+')

# ---- Words -------------------------------------------------------------------------------------
# Two things about Vietnamese defeat a naive word index:
#   - Diacritics change meaning. Without them "bán" (sell) becomes "ban" like "bạn" (you, a stop
#     word), "thời tiết" (weather) shares "thoi" with "thói quen" (habit), "quý" (quarter) looks
#     like the "quy" of "quy trình". So a marked word is indexed both as written (full weight) and
#     folded (half weight), and someone typing without marks still gets a match.
#   - Meaning sits in syllable pairs ("khách hàng", "quá hạn", "bán hàng"). Pairs weigh as much as
#     single words, so a skill holding the phrase beats one with the syllables scattered around.
# Other Latin-script languages simply carry fewer marks; unspaced scripts go through
# section_select.words.
_WORD_RUN = re.compile(r'[^\W_]+', re.UNICODE)
_FOLDED_WEIGHT = 0.5  # the folded twin of a word typed with its marks
_EXPANSION_WEIGHT = 0.8  # English word standing for a Vietnamese skill concept (_CONCEPT_ROWS)
_BUSINESS_EXPANSION_WEIGHT = 0.4  # tool_finder.CONCEPTS are broader ("doanh thu" -> report...)

# Stop words kept with their marks; folding them would also drop "bán" (as "bạn") or "quá hạn"
# (as "quá").
_MARKED_STOP = frozenset(
    """
    hôm nay qua ngày mai tuần trước tháng năm giờ phút
    của cho các những trong ngoài trên dưới vào ra từ đến về với và hoặc là theo bằng lên xuống
    có không được nào đang đã sẽ
    này kia đó đây đấy một hai ba
    tôi anh em mình chị bạn người con cái
    giúp giùm dùm hãy nhé nha nhá ạ ơi hộ
    đi thì mà như rất quá cần muốn dùng việc gì sao thế bao nhiêu làm vậy rồi nữa luôn thêm
    """.split()
)

# What people ask skills to produce, mapped to the words skill authors write (tool_finder.CONCEPTS
# already covers business data). Plenty of brains run English skills (the Anthropic set: docx,
# pptx, xlsx, pdf...) for owners who ask in Vietnamese. Each row: the English words, then the
# phrases that call for them, as typed and folded. Generic phrases only.
_CONCEPT_ROWS = (
    # files and documents
    (
        'presentation slide deck pptx powerpoint',
        ('thuyet trinh', 'trinh chieu', 'bai trinh bay', 'slide', 'slides'),
    ),
    ('spreadsheet excel xlsx sheet formula', ('bang tinh', 'excel', 'google sheet')),
    ('formula', ('cong thuc',)),
    ('document docx word', ('van ban', 'tai lieu word', 'file word', 'word', 'muc luc')),
    ('contract agreement document', ('hop dong',)),
    ('file read upload', ('doc file', 'mo file', 'file dinh kem', 'tep')),
    ('extract', ('trich xuat', 'boc tach')),
    ('merge combine', ('gop', 'ghep')),
    ('split', ('tach file', 'chia file')),
    (
        'form fill paperwork application passport',
        ('dien form', 'dien mau', 'dien don', 'to khai', 'giay to', 'thu tuc', 'ho chieu'),
    ),
    # writing, content
    ('write draft compose', ('viet', 'soan', 'soan thao')),
    ('summary summarize summarise brief', ('tom tat', 'tom luoc')),
    ('translate translation', ('dich', 'ban dich', 'phien dich')),
    ('script', ('kich ban',)),
    (
        'writing style voice tone',
        ('giong van', 'van phong', 'cach viet', 'giong cua anh', 'giong cua toi'),
    ),
    ('announcement communication update', ('thong bao', 'thong bao noi bo')),
    ('internal company', ('noi bo',)),
    ('company business', ('cong ty', 'doanh nghiep')),
    ('morning brief briefing', ('ban tin', 'ban tin sang', 'dau ngay', 'buoi sang')),
    ('sales page landing', ('trang ban hang', 'trang dich', 'landing page')),
    ('thank thanks', ('cam on',)),
    # pictures, video and design
    ('image picture illustration', ('hinh anh', 'anh minh hoa', 'tao anh')),
    ('draw paint painting art illustration', ('ve', 've tranh', 'tranh')),
    ('watercolor watercolour', ('mau nuoc',)),
    ('art artistic', ('nghe thuat',)),
    ('gif animated animation', ('anh dong', 'hinh dong', 'gif')),
    ('video', ('video', 'clip')),
    ('design interface ui frontend', ('thiet ke', 'giao dien')),
    ('beautiful polished aesthetic', ('dep', 'dep mat', 'chuyen nghiep')),
    ('distinctive unique', ('khac biet', 'doc dao')),
    ('brand', ('thuong hieu',)),
    ('font typography', ('phong chu', 'font chu')),
    ('website web site page', ('trang web', 'website')),
    # code and building things
    ('create build generate new', ('tao', 'tao ra', 'tao moi', 'xay dung', 'lam moi')),
    ('new', ('moi',)),
    ('edit modify improve', ('sua', 'chinh sua', 'bien tap', 'cai thien')),
    ('code programming', ('lap trinh', 'ma nguon')),
    ('bug error', ('loi',)),
    ('review audit check', ('ra soat', 'danh gia', 'kiem tra')),
    ('security vulnerability', ('bao mat', 'lo hong')),
    ('server', ('may chu',)),
    ('connect integration connector mcp', ('ket noi', 'tich hop')),
    ('import', ('nhap', 'nhap vao', 'chuyen sang', 'chuyen tu')),
    ('memory', ('bo nho', 'ky uc')),
    # research and learning
    ('research', ('nghien cuu',)),
    ('compare comparison', ('so sanh',)),
    ('source citation', ('nguon', 'trich dan', 'dan nguon')),
    ('competitor competitive', ('doi thu', 'canh tranh')),
    ('learn understand', ('hoc', 'tim hieu', 'hieu')),
    ('explain why understanding', ('giai thich', 'vi sao', 'tai sao')),
    ('guide teach tutorial', ('huong dan', 'day')),
    # money matters
    ('calculate calculation estimate', ('tinh', 'tinh toan', 'tinh thu', 'uoc tinh')),
    ('loan mortgage', ('vay', 'khoan vay', 'tra gop', 'vay mua nha')),
    ('interest rate compound', ('lai suat', 'lai kep', 'lai')),
    ('retirement', ('huu tri', 'nghi huu')),
    ('tax', ('thue',)),
    ('reimbursement expense', ('hoan ung', 'thanh toan lai', 'chung tu chi')),
    ('legal law', ('phap ly', 'luat')),
    # daily errands
    ('cancel unsubscribe stop', ('huy', 'huy bo', 'ngung')),
    ('subscription membership', ('goi dang ky', 'thue bao', 'goi thanh vien')),
    ('return item', ('tra hang',)),
    ('refund', ('hoan tien',)),
    (
        'book booking reservation appointment',
        ('dat', 'dat cho', 'dat ban', 'dat lich', 'dat truoc'),
    ),
    ('food meal order restaurant delivery', ('do an', 'mon an', 'dat do an', 'goi do an')),
    ('grocery groceries shopping', ('di cho', 'mua do', 'mua sam', 'thuc pham')),
    ('call phone', ('goi dien', 'cuoc goi', 'dien thoai')),
    ('hire service provider help', ('thue nguoi', 'tim nguoi', 'thue tho', 'tho')),
    ('cleaning clean', ('don nha', 'don dep', 've sinh')),
    ('moving', ('chuyen nha',)),
    ('repair handyman', ('sua chua', 'sua nha')),
    (
        'event party birthday wedding planning',
        ('sinh nhat', 'dam cuoi', 'tiec', 'bua tiec', 'su kien', 'to chuc'),
    ),
    ('restaurant', ('nha hang',)),
    ('hotel', ('khach san',)),
    ('flight', ('ve may bay', 'chuyen bay')),
    ('prescription pharmacy medication refill', ('thuoc', 'don thuoc', 'nha thuoc')),
    ('doctor appointment', ('bac si', 'kham benh')),
    # planning, people and places
    ('plan planner planning', ('ke hoach', 'len ke hoach')),
    ('itinerary travel trip', ('lich trinh', 'du lich')),
    ('workout exercise fitness', ('tap luyen', 'tap gym', 'the duc')),
    ('meal recipe menu', ('thuc don', 'nau an')),
    ('productivity time', ('nang suat', 'quan ly thoi gian')),
    ('habit', ('thoi quen',)),
    ('hiring recruiting job', ('tuyen dung',)),
    ('interview', ('phong van',)),
    ('voice tts speech audio', ('giong doc', 'doc thanh tieng', 'long tieng')),
    ('note', ('ghi chu',)),
)


def _singular(word: str) -> str:
    """tool_finder.stem (drops a plural s) plus English -es and -ies plurals: "speeches" ->
    "speech", "boxes" -> "box", "summaries" -> "summary"."""
    if len(word) > 4:
        if word.endswith(('ches', 'shes', 'sses', 'xes', 'zes')):
            return word[:-2]
        if word.endswith('ies'):
            return word[:-3] + 'y'
    return tool_finder.stem(word)


def _concept_table() -> dict:
    """Folded, stemmed phrase -> English words it stands for (rows sharing a phrase add up)."""
    table: dict = {}
    for english, phrases in _CONCEPT_ROWS:
        meaning = tuple(dict.fromkeys(_singular(word) for word in english.split()))
        for phrase in phrases:
            key = ' '.join(_singular(word) for word in tool_finder.fold(phrase).split())
            if key:
                table[key] = table.get(key, ()) + meaning
    return table


_CONCEPTS = _concept_table()
_LONGEST_CONCEPT = max(len(key.split()) for key in _CONCEPTS)


def _concept_spans(toks: list) -> list:
    """[(start, length, English words)] of the concepts a token list names, longest phrase first.

    A single-word concept never matches a stop word: folded, "về" (about) reads "ve" like "vẽ"
    (draw).
    """
    folded = [plain for _marked, plain in toks]
    total = len(folded)
    spans = []
    pos = 0
    while pos < total:
        found = None
        for size in range(min(_LONGEST_CONCEPT, total - pos), 0, -1):
            meaning = _CONCEPTS.get(' '.join(folded[pos : pos + size]))
            if meaning and (size > 1 or not _stopword(toks[pos])):
                found = (pos, size, meaning)
                break
        if found is None:
            pos += 1
        else:
            spans.append(found)
            pos += found[1]
    return spans


def _latin_tokens(text: str) -> list:
    """[(as written or "", folded)] for the Latin words of `text`, in order.

    The written form is kept only for words with marks ("bán"). Folded words are stemmed ("orders"
    -> "order"), and snake or kebab names come apart.
    """
    tokens = []
    lowered = unicodedata.normalize('NFC', str(text or '').lower())
    for raw in _WORD_RUN.findall(lowered):
        plain = tool_finder.fold(raw)
        if not plain.isascii():
            continue  # another script, see _non_latin_words
        if len(plain) < 2 and not plain.isdigit():
            continue
        tokens.append((raw if raw != plain else '', _singular(plain)))
    return tokens


def _stopword(tok: tuple) -> bool:
    marked, plain = tok
    if marked:
        return marked in _MARKED_STOP
    return plain in tool_finder._STOP


def _non_latin_words(text: str) -> list:
    """Words of non-Latin scripts (character pairs where the script has no spaces)."""
    return [word for word in section_select.words(text) if not word.isascii()]


def _index_terms(text: str) -> list:
    """All index terms of a text: words folded and as written, word pairs both ways, other
    scripts."""
    toks = _latin_tokens(text)
    terms = []
    for marked, plain in toks:
        terms.append(plain)
        if marked:
            terms.append(marked)
    for left, right in zip(toks, toks[1:]):
        if _stopword(left) and _stopword(right):
            continue
        terms.append(f'{left[1]} {right[1]}')
        if left[0] or right[0]:
            terms.append(f'{left[0] or left[1]} {right[0] or right[1]}')
    terms.extend(_non_latin_words(text))
    return terms


def _plain_terms(text: str) -> list:
    """Folded words only, for when a rough idea of what a text says is enough."""
    return [plain for _marked, plain in _latin_tokens(text)] + _non_latin_words(text)


def _word_alternatives(tok: tuple) -> tuple:
    marked, plain = tok
    if not marked:
        return ((plain, 1.0),)
    if plain in tool_finder._STOP:
        return ((marked, 1.0),)
    return ((marked, 1.0), (plain, _FOLDED_WEIGHT))


def _weighted(words, weight: float) -> tuple:
    return tuple((word, weight) for word in words)


def _request_groups(text: str, weight: float) -> list:
    """[(alternatives, weight, core)] for one message; alternatives are ((term, weight), ...).

    Every meaningful word gives a group (as written, then folded at half weight), so does every
    word pair and every word of another script. A skill concept the message names ("đồ ăn", "vẽ",
    "thuyết trình") adds its English words to that SAME group, so an English skill covers the
    meaning as well as a Vietnamese one; the syllables of a phrase concept then get no group of
    their own ("đồ" or "ăn" alone say little). tool_finder's business concepts ("doanh thu" ->
    revenue, report, total...) are broader: they only nudge the score and are not core, meaning
    they do not count towards how much of the request a skill covers.
    """
    text = str(text or '')
    if not text.strip():
        return []
    toks = _latin_tokens(text)
    literal = {plain for _marked, plain in toks}
    word_extra, pair_extra, inside_phrase = {}, {}, set()
    for start, size, meaning in _concept_spans(toks):
        added = [word for word in meaning if word not in literal]
        if size == 1:
            word_extra.setdefault(start, []).extend(added)
        else:
            pair_extra.setdefault(start, []).extend(added)
            inside_phrase.update(range(start, start + size))

    groups = []
    for pos, tok in enumerate(toks):
        if pos in inside_phrase or _stopword(tok) or tok[1].isdigit():
            continue
        alternatives = _word_alternatives(tok) + _weighted(
            word_extra.get(pos, ()), _EXPANSION_WEIGHT
        )
        groups.append((alternatives, weight, True))
    for pos, (left, right) in enumerate(zip(toks, toks[1:])):
        filler = _stopword(left) and _stopword(right) and pos not in pair_extra
        if filler or left[1].isdigit() or right[1].isdigit():
            continue
        plain_pair = f'{left[1]} {right[1]}'
        if left[0] or right[0]:
            written_pair = f'{left[0] or left[1]} {right[0] or right[1]}'
            alternatives = ((written_pair, 1.0), (plain_pair, _FOLDED_WEIGHT))
        else:
            alternatives = ((plain_pair, 1.0),)
        alternatives += _weighted(pair_extra.get(pos, ()), _EXPANSION_WEIGHT)
        groups.append((alternatives, weight, True))
    for word in _non_latin_words(text):
        groups.append((((word, 1.0),), weight, True))

    business, _loose = tool_finder.parse_query(text)
    for concept in business:
        extra = _weighted(
            [word for word in concept if word not in literal], _BUSINESS_EXPANSION_WEIGHT
        )
        if extra:
            groups.append((extra, weight, False))
    return groups


def _squash(text: str, limit: int) -> str:
    """Whitespace collapsed to single spaces, trimmed, cut at `limit` characters."""
    return _SPACES.sub(' ', str(text or '')).strip()[:limit]


def _spelled_name(value: str) -> str:
    """A slug or name folded to lowercase ASCII words separated by single spaces."""
    return ' '.join(re.split(r'[^0-9a-z]+', tool_finder.fold(value))).strip()


# ---- One skill ---------------------------------------------------------------------------------
@dataclass
class SkillDoc:
    slug: str
    name: str
    group: str
    description: str
    when: str = ''
    headings: tuple = ()
    learned: tuple = ()
    tf: Counter = field(default_factory=Counter)
    name_words: frozenset = frozenset()
    length: float = 1.0
    exact: tuple = ()  # multi-word folded slug/name: a request that contains it names the skill
    whole: tuple = ()  # folded slug/name of any length: a request that is only the name


def _when_and_headings(body: str) -> tuple:
    """(text of the "When to use" section, all headings) of a skill body, ignoring code blocks."""
    headings, when_lines = [], []
    when_level = None  # heading level of the open "When to use" section
    fenced = False
    for line in str(body or '').splitlines():
        if _CODE_FENCE.match(line):
            fenced = not fenced
            continue
        if fenced:
            continue
        heading = _MARKDOWN_HEADING.match(line)
        if heading is None:
            if when_level is not None:
                when_lines.append(line)
            continue
        title = heading.group(2).strip()
        if len(headings) < _HEADINGS_KEPT:
            headings.append(title)
        level = len(heading.group(1))
        if when_level is not None and level <= when_level:
            when_level = None  # a heading at the same or a higher level closes the section
        if when_level is None and _WHEN_TITLE.search(tool_finder.fold(title)):
            when_level = level
    return _squash('\n'.join(when_lines), _WHEN_CHARS), tuple(headings)


def _skill_body(path: str) -> str:
    try:
        with open(path, 'rb') as fh:
            head = fh.read(_BODY_READ_BYTES)
    except (OSError, TypeError, ValueError):
        return ''
    _front, body = skill_router.split_frontmatter(head.decode('utf-8', errors='replace'))
    return body


def _build_doc(meta: dict, body: str, learned: tuple) -> SkillDoc:
    slug = str(meta.get('slug') or '').strip()
    name = _squash(meta.get('name') or slug, 200)
    group = _squash(meta.get('group') or '', 120)
    description = _squash(meta.get('description') or '', skill_router.SKILL_DESC_MAX)
    when, headings = _when_and_headings(body)
    slug_words = slug.replace('-', ' ')

    sources = [
        (slug_words, _DESCRIPTION_WEIGHT),
        (name, _DESCRIPTION_WEIGHT),
        (description, _DESCRIPTION_WEIGHT),
        (when, _WHEN_WEIGHT),
        (group, _GROUP_WEIGHT),
    ]
    sources += [(heading, _HEADING_WEIGHT) for heading in headings]
    sources += [(phrase, _LEARNED_WEIGHT) for phrase in learned]
    counts = Counter()
    for text, weight in sources:
        for term in _index_terms(text):
            counts[term] += weight

    # Only a name of two or more words counts as naming the skill outright: "notes" or "learn" in a
    # request is an ordinary word, "thu-tay-email-sequence" is not.
    spellings = {_spelled_name(value) for value in (slug, name)}
    return SkillDoc(
        slug=slug,
        name=name,
        group=group,
        description=description,
        when=when,
        headings=headings,
        learned=tuple(learned),
        tf=counts,
        name_words=frozenset(_index_terms(slug_words) + _index_terms(name)),
        length=max(1.0, sum(counts.values())),
        exact=tuple(sorted(s for s in spellings if len(s.split()) >= 2 and len(s) >= 8)),
        whole=tuple(sorted(s for s in spellings if s)),
    )


# ---- The index ---------------------------------------------------------------------------------
@dataclass
class Match:
    slug: str
    name: str
    group: str
    description: str
    score: float  # in "one word only this skill has"
    coverage: float  # idf-weighted share of the request the skill covers
    margin: float = 0.0  # set on the first suggestion: its score over the best other skill's

    def as_dict(self) -> dict:
        return {
            'slug': self.slug,
            'name': self.name,
            'group': self.group,
            'description': self.description,
            'score': round(self.score, 3),
            'coverage': round(self.coverage, 3),
        }


class SkillIndex:
    def __init__(self, docs: list):
        self.docs = [doc for doc in docs if doc.slug]
        count = max(1, len(self.docs))
        doc_freq = Counter()
        for doc in self.docs:
            doc_freq.update(set(doc.tf) | set(doc.name_words))
        self.idf_of = {
            term: math.log(1 + (count - seen + 0.5) / (seen + 0.5))
            for term, seen in doc_freq.items()
        }
        # idf of a term found in exactly one skill: the unit every score is expressed in
        self.solo_idf = math.log(1 + (count - 0.5) / 1.5)
        if self.docs:
            self.mean_length = sum(doc.length for doc in self.docs) / len(self.docs)
        else:
            self.mean_length = 1.0

    def __len__(self):
        return len(self.docs)

    def _best_alternative(self, doc: SkillDoc, alternatives, norm: float) -> tuple:
        """(best BM25 value, idf of that alternative, highest idf on offer) for one group."""
        best = best_idf = top_idf = 0.0
        for term, term_weight in alternatives:
            idf = self.idf_of.get(term)
            if not idf:
                continue
            weighted_idf = term_weight * idf
            top_idf = max(top_idf, weighted_idf)
            freq = doc.tf.get(term, 0.0)
            bonus = _NAME_BONUS if term in doc.name_words else 0.0
            saturation = freq * (_BM25_K1 + 1) / (freq + norm) if freq else 0.0
            value = term_weight * idf * (bonus + saturation)
            if value > best:
                best, best_idf = value, weighted_idf
        return best, best_idf, top_idf

    def _fit(self, doc: SkillDoc, groups: list) -> tuple:
        """(score, coverage) of one skill for the request groups."""
        norm = _BM25_K1 * (1 - _BM25_B + _BM25_B * doc.length / self.mean_length)
        score = covered = coverable = 0.0
        for alternatives, group_weight, core in groups:
            best, best_idf, top_idf = self._best_alternative(doc, alternatives, norm)
            score += group_weight * best
            if core:
                coverable += group_weight * top_idf
                covered += group_weight * best_idf
        return score, (covered / coverable if coverable else 0.0)

    def _meaning(self, alternatives) -> float:
        return max(
            (weight * self.idf_of.get(term, 0.0) for term, weight in alternatives), default=0.0
        )

    def rank(self, query: str, recent=()) -> list:
        """Every skill that matches at all, best first, as [Match].

        `recent` holds the previous user messages, newest first. They weigh less, and only help
        decide when this message itself says little ("ok, do it").
        """
        groups = list(_request_groups(query, 1.0))
        # The request lives in this message when its words mean something to the skills; a short
        # follow-up ("ok, làm tiếp đi") does not, and then earlier messages count as core too.
        strength = sum(self._meaning(alts) for alts, _weight, core in groups if core)
        self_sufficient = strength >= 1.5 * self.solo_idf
        for earlier, earlier_weight in zip(list(recent or ()), RECENT_WEIGHTS):
            groups.extend(
                (alts, weight, core and not self_sufficient)
                for alts, weight, core in _request_groups(earlier, earlier_weight)
            )
        if not groups or not self.docs:
            return []
        padded = ' ' + ' '.join(re.split(r'[^0-9a-z]+', tool_finder.fold(query))) + ' '
        bare = padded.strip()
        matches = []
        for doc in self.docs:
            score, coverage = self._fit(doc, groups)
            named = any(f' {spelling} ' in padded for spelling in doc.exact) or bare in doc.whole
            if named:
                # The request names the skill ("dùng skill thu-tay-email-sequence"): it is the one.
                score, coverage = score + 4 * self.solo_idf, 1.0
            if score > 0:
                units = score / self.solo_idf if self.solo_idf else score
                matches.append(
                    Match(doc.slug, doc.name, doc.group, doc.description, units, coverage)
                )
        matches.sort(key=lambda m: (-m.score, m.slug))
        return matches


_INDEXES: dict = {}
_INDEX_LOCK = threading.Lock()
_INDEXES_KEPT = 16


def _index_signature(root: Path, learned: dict) -> tuple:
    """Everything an index depends on: the skill files (by stat) and the learned requests. The
    shown/used counters are left out: they move nearly every turn without touching the index."""
    learned_key = hash(tuple(sorted((slug, texts) for slug, texts in learned.items() if texts)))
    return (skill_router.skill_manifest_signature(root), learned_key)


def index_for(root, lang: str = '', descriptions: dict | None = None) -> SkillIndex:
    """Index of one brain's enabled skills, rebuilt only when a skill file or the learned requests
    change.

    `descriptions` holds owner-applied routing descriptions ({slug: text}, improvement_routing)
    that replace the file's own for scoring. An unreadable brain gives an empty index; this never
    raises.
    """
    try:
        root = Path(root)
        frozen = skill_router._task_metadata(root, lang)
        key = (str(root.resolve()).casefold(), str(lang or ''))
        learned = _learned_by_skill(root)
        signature = None if frozen is not None else _index_signature(root, learned)
        with _INDEX_LOCK:
            cached = _INDEXES.get(key)
        cacheable = signature is not None and not descriptions
        if cached and cacheable and cached[0] == signature:
            return cached[1]
        manifests = frozen if frozen is not None else skill_router.list_enabled_meta(root, lang)
        docs = []
        for manifest in manifests:
            slug = str(manifest.get('slug') or '')
            # A bound improvement task works on a frozen projection of the skills, so it is
            # ranked by that projection's descriptions alone, never by the files on disk.
            body = '' if frozen is not None else _skill_body(manifest.get('path') or '')
            meta = dict(manifest)
            if descriptions and slug in descriptions:
                meta['description'] = descriptions[slug]
            docs.append(_build_doc(meta, body, learned.get(slug, ())))
        index = SkillIndex(docs)
        if cacheable:
            with _INDEX_LOCK:
                if len(_INDEXES) >= _INDEXES_KEPT:
                    _INDEXES.pop(next(iter(_INDEXES)))
                _INDEXES[key] = (signature, index)
        return index
    except Exception as exc:  # noqa: BLE001 - finding a skill never breaks a turn
        print(f'[skill_finder] index: {type(exc).__name__}: {exc}', file=sys.stderr)
        return SkillIndex([])


def clear_cache() -> None:
    with _INDEX_LOCK:
        _INDEXES.clear()


# ---- Search and suggestions ------------------------------------------------------------------
def search(
    root, query: str, limit: int = 5, lang: str = '', min_units: float = SEARCH_MIN_UNITS
) -> list:
    """Skills for an explicit search by the model, as dicts, best first. Never raises."""
    try:
        hits = [m for m in index_for(root, lang).rank(query) if m.score >= min_units]
        return [m.as_dict() for m in hits][: max(1, int(limit or 5))]
    except Exception as exc:  # noqa: BLE001
        print(f'[skill_finder] search: {type(exc).__name__}: {exc}', file=sys.stderr)
        return []


def _apply_history(root, session: str, ranked: list) -> list:
    """Reweigh by what the brain has learned: a skill loaded in this chat a moment ago gains a
    little (follow-ups often need it again), one suggested often but rarely loaded loses a little."""
    stats = _skill_stats(root)
    sticky = _recent_loads(root, session)
    reweighed = []
    for match in ranked:
        factor = 1.0
        record = stats.get(match.slug) or {}
        shown = int(record.get('shown') or 0)
        used = int(record.get('used') or 0)
        if shown >= 6 and used / shown < 0.15:
            factor *= 0.8
        if match.slug in sticky:
            factor *= 1.25
        reweighed.append(
            Match(
                match.slug,
                match.name,
                match.group,
                match.description,
                match.score * factor,
                match.coverage,
            )
        )
    reweighed.sort(key=lambda m: (-m.score, m.slug))
    return reweighed


def index_from_manifests(manifests, descriptions: dict | None = None) -> SkillIndex:
    """An index over skill manifests ({slug, name, group, description}) with no body and nothing
    learned.

    It is the deterministic model the routing-description evaluator scores with
    (improvement_routing.route), where only the description may differ between the two views it
    compares. `descriptions` replaces some of them.
    """
    docs = []
    for manifest in manifests or []:
        meta = dict(manifest)
        slug = str(meta.get('slug') or '')
        if descriptions and slug in descriptions:
            meta['description'] = descriptions[slug]
        docs.append(_build_doc(meta, '', ()))
    return SkillIndex(docs)


def _good_enough(match: Match, top: float) -> bool:
    return (
        match.score >= SUGGEST_MIN_UNITS
        and match.coverage >= SUGGEST_MIN_COVERAGE
        and match.score >= SUGGEST_RELATIVE * top
    )


def choose(
    idx: SkillIndex, query: str, recent=(), *, root=None, session: str = '', exclude=()
) -> list:
    """Suggestions from an index for a request, best first, at most SUGGEST_MAX.

    The first one carries its margin over the second best of ALL skills. With `root` the brain's
    learned weights are applied (see _apply_history).
    """
    if not len(idx):
        return []
    ranked = idx.rank(query, recent)
    if root is not None:
        ranked = _apply_history(root, session, ranked)
    skipped = set(exclude or ())
    ranked = [m for m in ranked if m.slug not in skipped]
    if not ranked:
        return []
    leader = ranked[0]
    top = leader.score
    picked = [m for m in ranked if _good_enough(m, top)][:SUGGEST_MAX]
    if picked and picked[0] is leader:
        runner_up = ranked[1].score if len(ranked) > 1 else 0.0
        picked[0] = replace(leader, margin=(top / runner_up) if runner_up else 0.0)
    return picked


def suggest(
    root,
    query: str,
    recent=(),
    session: str = '',
    lang: str = '',
    exclude=(),
    descriptions: dict | None = None,
) -> list:
    """Skills worth showing the model this turn, best first (at most SUGGEST_MAX), or [] when none
    fits well enough. Never raises."""
    try:
        index = index_for(root, lang, descriptions)
        return choose(index, query, recent, root=root, session=session, exclude=exclude)
    except Exception as exc:  # noqa: BLE001
        print(f'[skill_finder] suggest: {type(exc).__name__}: {exc}', file=sys.stderr)
        return []


def decision(matches: list) -> dict:
    """What the main chat does with a request, as data. `action` is "load" (the first skill's body
    is preloaded), "suggest" (skills are offered with their description and the model picks) or
    "none"; `slug` is the first skill."""
    if not matches:
        return {'action': 'none', 'slug': '', 'suggested': [], 'score': 0.0}
    first = matches[0]
    return {
        'action': 'load' if confident(matches) else 'suggest',
        'slug': first.slug,
        'suggested': [m.slug for m in matches],
        'score': round(first.score, 6),
    }


def confident(matches: list) -> bool:
    """Is the first match clear enough to preload its body before the model asks (Phase 8)?"""
    if not matches:
        return False
    first = matches[0]
    if first.score < LOAD_MIN_UNITS or first.coverage < LOAD_MIN_COVERAGE:
        return False
    return first.margin == 0.0 or first.margin >= LOAD_MARGIN


SUGGESTIONS_HEAD = (
    '[Skills that may fit this request, best first. Load one (naota_use_skill name=<slug>, or read '
    'its SKILL.md) only if it really matches what is asked; otherwise ignore this list.'
)


def _suggestion_line(match: Match) -> str:
    label = match.name if match.name and match.name != match.slug else ''
    if match.group:
        label = f'{label} · {match.group}' if label else match.group
    shown_label = f' ({label})' if label else ''
    return f'- `{match.slug}`{shown_label}: {match.description or "(no description)"}'


def render_suggestions(matches: list, head: str = SUGGESTIONS_HEAD) -> str:
    """The suggestions block, in English like all prompt text. Descriptions stay whole while the
    block is within budget; later ones are shortened past it."""
    if not matches:
        return ''
    lines = [head]
    spent = len(head)
    for position, match in enumerate(matches):
        line = _suggestion_line(match)
        if position and spent + len(line) > SUGGEST_CHARS:
            line = line[: max(200, SUGGEST_CHARS - spent)].rstrip() + '…'
        lines.append(line)
        spent += len(line) + 1
    return '\n'.join(lines) + ']'


def strip_suggestions(text):
    """The message with the suggestions block removed from its head, for code that reads the
    turn's request (section_select). The block is one paragraph, since descriptions are one line,
    closed by "]" and a blank line."""
    if not (isinstance(text, str) and text.startswith(SUGGESTIONS_HEAD)):
        return text
    close = text.find(']\n\n')
    if close < 0:
        return text
    return text[close + 3 :]


def turn_block(root, query: str, recent=(), session: str = '', lang: str = '') -> str:
    """One owner turn's suggestions, ready for the head of the turn ("" when nothing fits), noted
    for learning. Never raises."""
    try:
        matches = suggest(root, query, recent, session, lang)
        note_suggested(root, session, [m.slug for m in matches], query)
        return render_suggestions(matches)
    except Exception as exc:  # noqa: BLE001
        print(f'[skill_finder] turn: {type(exc).__name__}: {exc}', file=sys.stderr)
        return ''


# ---- Learning ----------------------------------------------------------------------------------
# State lives in <brain>/Naota/skill-routing.json, beside skill-usage.json and for the same reason:
# it is runtime data owned by the server and never goes into the person's SKILL.md.
# Shape: {"version": 1, "skills": {<slug>: {"shown": int, "used": int,
#                                            "learned": [{"text": str, "n": int, "at": float}]}}}
LEARNED_MAX = 12  # requests kept per skill (most used, then newest, first)
LEARNED_CHARS = 240
_PENDING_TTL = 3 * 3600  # how long a suggestion still counts for a following load
_STICKY_TTL = 2 * 3600
_FLUSH_EVERY = 120  # minimum seconds between writes that only update counters
_STATE_LOCK = threading.Lock()
_PENDING: dict = {}  # (root, session) -> {"slugs": set, "query": str, "at": float}
_LOADED: dict = {}  # (root, session) -> {slug: at}
_STATE: dict = {}  # root -> {"data": dict, "dirty": bool, "flushed": float, "sig": tuple}
_SESSIONS_KEPT = 2000  # pending/loaded entries before old ones are dropped


def routing_path(root) -> Path:
    return Path(root) / 'Naota' / 'skill-routing.json'


def _brain_key(root) -> str:
    try:
        return str(Path(root).resolve()).casefold()
    except (OSError, RuntimeError, ValueError):
        return str(root)


def _file_stamp(path: Path):
    try:
        info = path.stat()
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_size)


def _state_for(root) -> dict:
    """One brain's sidecar, read once and then kept. A file changed on disk is read again, and a
    damaged one starts empty."""
    key = _brain_key(root)
    path = routing_path(root)
    stamp = _file_stamp(path)
    current = _STATE.get(key)
    if current is not None and (current['dirty'] or current['sig'] == stamp):
        return current
    data = {}
    if stamp is not None:
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            data = {}
    if not (isinstance(data, dict) and isinstance(data.get('skills'), dict)):
        data = {'version': 1, 'skills': {}}
    current = {'data': data, 'dirty': False, 'flushed': time.time(), 'sig': stamp}
    _STATE[key] = current
    return current


def _write_atomically(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix='.skill-routing-', suffix='.tmp'
    )
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as out:
            json.dump(data, out, ensure_ascii=False, indent=1)
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _save_state(root, cur: dict, force: bool = False) -> None:
    if not cur['dirty']:
        return
    if not force and time.time() - cur['flushed'] < _FLUSH_EVERY:
        return
    path = routing_path(root)
    try:
        _write_atomically(path, cur['data'])
        info = path.stat()
        cur.update(dirty=False, flushed=time.time(), sig=(info.st_mtime_ns, info.st_size))
    except Exception as exc:  # noqa: BLE001 - learning is best effort
        print(f'[skill_finder] write: {type(exc).__name__}: {exc}', file=sys.stderr)


def _skill_record(cur: dict, slug: str) -> dict:
    skills = cur['data'].setdefault('skills', {})
    record = skills.get(slug)
    if isinstance(record, dict):
        return record
    record = {'learned': [], 'shown': 0, 'used': 0}
    skills[slug] = record
    return record


def _skill_stats(root) -> dict:
    try:
        with _STATE_LOCK:
            skills = _state_for(root)['data'].get('skills') or {}
            return {slug: dict(rec) for slug, rec in skills.items() if isinstance(rec, dict)}
    except Exception:  # noqa: BLE001
        return {}


def _usable_items(record: dict) -> list:
    return [
        item
        for item in (record.get('learned') or [])
        if isinstance(item, dict) and item.get('text')
    ]


def _by_use(item: dict) -> tuple:
    return (-int(item.get('n') or 0), -float(item.get('at') or 0))


def _learned_by_skill(root) -> dict:
    phrases = {}
    for slug, record in _skill_stats(root).items():
        items = record.get('learned') if isinstance(record.get('learned'), list) else []
        phrases[slug] = tuple(
            str(item.get('text') or '')
            for item in items
            if isinstance(item, dict) and item.get('text')
        )
    return phrases


def learned(root, slug: str) -> list:
    """Requests remembered for one skill, most used first."""
    record = _skill_stats(root).get(str(slug or '')) or {}
    return sorted(_usable_items(record), key=_by_use)


def _recent_loads(root, session: str) -> set:
    if not session:
        return set()
    now = time.time()
    with _STATE_LOCK:
        loads = _LOADED.get((_brain_key(root), session)) or {}
        return {slug for slug, at in loads.items() if now - at < _STICKY_TTL}


def note_suggested(root, session: str, slugs, query: str) -> None:
    """Record this turn's suggestions so a following load can be told apart as hit or miss. Never
    raises."""
    if not session:
        return
    try:
        offered = [slug for slug in (slugs or []) if slug]
        with _STATE_LOCK:
            _PENDING[(_brain_key(root), session)] = {
                'slugs': set(offered),
                'query': _squash(query, LEARNED_CHARS),
                'at': time.time(),
            }
            if len(_PENDING) > _SESSIONS_KEPT:
                oldest = sorted(_PENDING, key=lambda k: _PENDING[k]['at'])[:500]
                for stale in oldest:
                    _PENDING.pop(stale, None)
            if offered:
                state = _state_for(root)
                for slug in offered:
                    record = _skill_record(state, slug)
                    record['shown'] = int(record.get('shown') or 0) + 1
                state['dirty'] = True
                _save_state(root, state)
    except Exception as exc:  # noqa: BLE001
        print(f'[skill_finder] note_suggested: {type(exc).__name__}: {exc}', file=sys.stderr)


def _remember_request(record: dict, text: str, now: float) -> None:
    """Count `text` for a skill (once more if already known, otherwise as new), keeping the
    LEARNED_MAX most used."""
    items = _usable_items(record)
    folded = tool_finder.fold(text)
    known = next((item for item in items if tool_finder.fold(item['text']) == folded), None)
    if known is None:
        items.append({'text': text, 'n': 1, 'at': now})
    else:
        known['n'] = int(known.get('n') or 1) + 1
        known['at'] = now
    items.sort(key=_by_use)
    record['learned'] = items[:LEARNED_MAX]


def note_load(root, slug: str, session: str) -> str:
    """An owner turn loaded a skill. Returns "hit" when it had been suggested, "learned" when it had
    not and the request is now stored for it, or "" when there is nothing to learn. Never raises."""
    slug = str(slug or '').strip()
    if not (slug and session):
        return ''
    try:
        now = time.time()
        with _STATE_LOCK:
            key = (_brain_key(root), session)
            _LOADED.setdefault(key, {})[slug] = now
            if len(_LOADED) > _SESSIONS_KEPT:
                _LOADED.pop(next(iter(_LOADED)))
            pending = _PENDING.get(key)
            if not pending or now - pending['at'] > _PENDING_TTL:
                return ''
            state = _state_for(root)
            record = _skill_record(state, slug)
            if slug in pending['slugs']:
                pending['slugs'].discard(slug)
                record['used'] = int(record.get('used') or 0) + 1
                state['dirty'] = True
                _save_state(root, state, force=True)
                return 'hit'
            request = pending.get('query') or ''
            if len(_plain_terms(request)) < 2:
                return ''
            _remember_request(record, request, now)
            pending['query'] = ''  # a request teaches one skill only
            state['dirty'] = True
            _save_state(root, state, force=True)
            return 'learned'
    except Exception as exc:  # noqa: BLE001
        print(f'[skill_finder] note_load: {type(exc).__name__}: {exc}', file=sys.stderr)
        return ''


def forget(root, slug: str, text: str = '') -> bool:
    """Drop one learned request of a skill, or all of them when `text` is empty. For the owner and
    for tests."""
    try:
        with _STATE_LOCK:
            state = _state_for(root)
            record = (state['data'].get('skills') or {}).get(slug)
            if not isinstance(record, dict):
                return False
            before = list(record.get('learned') or [])
            folded = tool_finder.fold(text)
            kept = []
            if text:
                kept = [x for x in before if tool_finder.fold(str(x.get('text') or '')) != folded]
            record['learned'] = kept
            state['dirty'] = True
            _save_state(root, state, force=True)
            return len(kept) != len(before)
    except Exception:  # noqa: BLE001
        return False


def reset_memory() -> None:
    """Drop all in-process state (tests)."""
    with _STATE_LOCK:
        _PENDING.clear()
        _LOADED.clear()
        _STATE.clear()
    clear_cache()
