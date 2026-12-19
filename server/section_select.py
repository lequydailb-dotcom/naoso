"""Give a model only the parts of a long skill its task needs, picked by Naota before loading.

Why it exists (owner, 18/11/2026): cutting what the model receives "mà không có cơ chế nào đó tìm
thông tin nạp thông minh trước khi nạp" would hurt the answers. So Naota itself makes the choice
before anything is loaded, and whenever it is unsure it loads everything, as it always did:

0. Only skills that are a menu of alternatives, where one request needs one part (naota-builder:
   an agent OR a loop OR a plugin...). A skill that is one procedure needs every part for a broad
   request: on seo-audit, a plain "audit my SEO" picked "On-Page" and dropped crawlability,
   indexation and speed. A skill is split only when it is in `MENU_SKILLS`, says
   `sections: select` in its frontmatter, or the owner lists it in settings
   (`context_runtime.skill_sections.skills`). Any other skill loads whole.
1. Every section is scored against the task (this turn's request plus what the model says it
   needs) in any language (see "Text in any language" below). Heading words weigh most, rare words
   more than common ones. Nothing is dropped unless a task word appears in the winning section's
   own heading.
2. Sections that state rules always come along: the text before the first section and, when the
   alternatives are grouped under one section, every other top-level section (the frame around the
   menu: when to use, steps, safety). In a skill without that shape, rule sections are found by
   heading words in 19 languages ("Quy trình", "Rules", "Reglas", "Regeln", "Правила", "ルール",
   "规则"...).
2b. A part saying that another part's thing must exist first pulls that part in too. The Workflow
   part of naota-builder says "Nếu workflow tham chiếu agent chưa tồn tại -> TẠO agent đó trước", so
   a workflow request also loads the Agent template. The real-model A/B found this: without it the
   model wrote the new agents from memory, with `description:` where the template has `role:`.
3. In doubt, load everything: no heading matches, too many sections match, or the pick would be
   almost the whole skill. A skill under 12,000 characters is never split.
4. The model is told what was left out: the end lists each other part and how to fetch it in one
   call.
5. Use teaches it: a part fetched after a selective load in two different turns is loaded up front
   from then on; a skill that needed two or more extra parts (or the whole) in two turns loads whole
   from then on. The record starts over when the skill text changes.
6. Rollout covers a share of chat sessions only (10% by default,
   `context_runtime.skill_sections.allocation_basis_points` in settings.json;
   NAOTA_SKILL_SECTIONS=0|1 forces it off or on everywhere), only the owner's own turns, never a
   bot talking to customers or a background job. The Off saving level turns it off.

The characters saved are reported to the tool result meter (shape "sections"), so the Usage page
counts them.
"""

import contextlib
import contextvars
import hashlib
import itertools
import json
import math
import os
import re
import threading
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

SKILL_MIN_CHARS = 12_000  # skills shorter than this always load whole
# Menu-shaped skills (point 0 above). A name is added only after tests/python/test_section_select.py
# has checked it request by request.
MENU_SKILLS = frozenset({'naota-builder'})
# Best score needed before anything may be left out.
MIN_SCORE = 1.5
# Sections scoring at least this share of the best one are loaded with it.
KEEP_RATIO = 0.6
# A pick this close to the full length is not worth splitting for.
MAX_SHARE = 0.85
# Share of chat sessions that get selective loading, in basis points: 1000 is 10%.
DEFAULT_BASIS_POINTS = 1000
SALT = 'skill-sections-v1'
# How many different turns must agree before a lesson is kept.
LEARN_MIN_TURNS = 2
# A fetch counts against the selective load before it only within this many seconds.
OPEN_LOAD_TTL_S = 1800
LEARN_MAX_KEYS = 500  # skill texts remembered in the learning file, oldest dropped first

# This turn's request; the API engines' tool loops set it from the last user message.
QUESTION: contextvars.ContextVar = contextvars.ContextVar('naota_turn_question', default='')

_CODE_FENCE = re.compile(r'^\s{0,3}(`{3,}|~{3,})')
_MARKDOWN_HEADING = re.compile(r'^(#{1,6})\s+(.*?)\s*#*\s*$')

# ---------------------------------------------------------------------------- text in any language
# Owner, 18/11/2026: "chúng ta làm naota cho toàn thế giới dùng chứ không chỉ tiếng việt ... cần phải
# có bộ khung để bất kỳ ngôn ngữ nào dùng trải nghiệm cũng tốt ngang nhau". Hence:
#   - words are cut by Unicode category, so any script works. Scripts written without spaces
#     (Chinese, Japanese, Thai, Lao, Khmer, Myanmar) become overlapping two-character pieces, the
#     way search engines index them;
#   - only Latin, Greek and Cyrillic accents are dropped ("Đơn" = "don", "Café" = "cafe"); marks
#     other scripts need to spell a word (Devanagari vowel signs, Japanese voicing marks, Arabic
#     letters) are kept;
#   - filler words ("create", "please", "tạo", "crea", "作って") are learned from the skill itself:
#     a word found in most of its parts cannot tell them apart. No per-language stopword lists;
#   - a menu skill's shared frame is found from its shape (point 2); the rule-heading and "make it
#     first" tables below are plain data, one entry per language, folded like the text they match;
#   - a request in a language other than the skill's reaches it through the model, which passes
#     `task` in the skill's language (naota_use_skill's description asks it to). If neither task
#     nor request matches, the skill loads whole: a missing language costs savings, never quality.

# Combining accents used by Latin, Greek and Cyrillic letters.
_ACCENTS = re.compile('[\u0300-\u036f]')
_UNSPACED_RANGES = ''.join(
    (
        '\u0e00-\u0eff',  # Thai, Lao
        '\u1000-\u109f',  # Myanmar
        '\u1780-\u17ff',  # Khmer
        '\u3040-\u30ff',  # Hiragana, Katakana
        '\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff',  # Han characters (also kanji and hanja)
        # Hangul is spaced, but particles cling to the noun (루프를 = 루프 + 를), so pairs match.
        '\uac00-\ud7af',
    )
)
_UNSPACED = re.compile(f'[{_UNSPACED_RANGES}]+')
_SCRIPT_RUNS = re.compile(f'[{_UNSPACED_RANGES}]+|[^{_UNSPACED_RANGES}]+')


def fold(text: str) -> str:
    """Casefold and drop Latin/Greek/Cyrillic accents ("Đơn hàng" -> "don hang"); other scripts
    are left as written."""
    plain = str(text or '').replace('đ', 'd').replace('Đ', 'D')
    stripped = _ACCENTS.sub('', unicodedata.normalize('NFD', plain))
    return unicodedata.normalize('NFC', stripped).casefold()


def _is_word_char(char: str) -> bool:
    return char == '_' or unicodedata.category(char)[0] in 'LNM'


def _tokens(text: str) -> list[str]:
    groups = itertools.groupby(text, key=_is_word_char)
    return [''.join(chars) for is_word, chars in groups if is_word]


def _run_words(run: str) -> list[str]:
    if _UNSPACED.fullmatch(run):
        if len(run) == 1:
            return [run]
        return [run[pos : pos + 2] for pos in range(len(run) - 1)]
    return [run] if len(run) > 1 else []


def words(text: str) -> list[str]:
    """Words of any language: whole words in scripts with spaces, overlapping pairs of characters
    in scripts without them ("作成する" -> 作成, 成す, する)."""
    found: list[str] = []
    for token in _tokens(fold(text)):
        for run in _SCRIPT_RUNS.findall(token):
            found.extend(_run_words(run))
    return found


def same_word(first: str, second: str) -> bool:
    """Two forms of one word: identical, or one is the other plus an ending of up to three letters
    ("loops", "agente", "цикла", "Schleifen", "döngüyü"), so inflecting languages still match a
    heading written in the plain form."""
    shorter, longer = sorted((first, second), key=len)
    inflected = len(shorter) >= 4 and len(longer) - len(shorter) <= 3 and longer.startswith(shorter)
    return first == second or inflected


# Inline code, bracketed notes and settings or paths inside a heading.
_HEADING_NOISE = re.compile(r'`[^`]*`|\([^)]*\)|\[[^\]]*\]|\S*[=/]\S*')


def head_words(title: str) -> list[str]:
    """The words saying what a part is about: its heading minus code, paths, settings and
    bracketed notes ("Plugin -> tool `naota_plugin` op=write (never hand over a zip)" -> plugin,
    tool). Markdown looks the same in every language, so this does too."""
    return words(_HEADING_NOISE.sub(' ', str(title or '')))


def _term_pattern(term: str) -> str:
    escaped = re.escape(term).replace('\\ ', r'\s+')
    if _UNSPACED.search(term):
        return escaped  # no spaces to delimit a word, so match it anywhere
    return rf'(?<!\w){escaped}(?!\w)'


def _table_re(table: dict[str, str]) -> re.Pattern[str]:
    """Compile a word table: one entry per language, terms separated by "|", folded like the
    text. A term from a spaced script has to stand as a whole word."""
    folded = (fold(raw.strip()) for entry in table.values() for raw in entry.split('|'))
    patterns = sorted((_term_pattern(term) for term in folded if term), key=len, reverse=True)
    return re.compile('|'.join(patterns))


# Headings that state rules, steps or safety; such a section joins every selection. Only used for
# skills without a menu container (point 2). Support a new language by adding an entry here.
RULE_HEADINGS: dict[str, str] = {
    'en': (
        'anti-pattern|anti-patterns|antipatterns|checklist|constraint|constraints|gotcha|'
        'gotchas|important|instruction|instructions|limit|limitation|limitations|limits|'
        'must|never|overview|pitfall|pitfalls|principle|principles|process|required|'
        'requirement|requirements|rule|rules|safety|step|steps|warning|warnings|when to use|'
        'workflow'
    ),
    'vi': (
        'an toàn|bắt buộc|chú ý|các bước|cảnh báo|giới hạn|khi nào dùng|không được|luật|'
        'lưu ý|nguyên lý|nguyên tắc|quy trình|quy tắc|rào|tổng quan'
    ),
    'es': (
        'advertencia|advertencias|cuándo usar|importante|instrucciones|límites|nunca|'
        'obligatorio|pasos|principios|proceso|prohibido|regla|reglas|requisitos|'
        'restricciones|resumen|seguridad'
    ),
    'pt': (
        'aviso|avisos|etapas|importante|instruções|limites|nunca|obrigatório|passos|'
        'princípios|processo|proibido|quando usar|regra|regras|requisitos|restrições|'
        'segurança|visão geral'
    ),
    'fr': (
        'aperçu|avertissement|avertissements|contraintes|exigences|important|instructions|'
        'interdit|jamais|limites|obligatoire|principes|processus|quand utiliser|règle|'
        'règles|sécurité|étapes'
    ),
    'de': (
        'ablauf|anforderungen|anleitung|einschränkungen|grenzen|hinweise|niemals|pflicht|'
        'prinzipien|prozess|regel|regeln|schritte|sicherheit|verboten|wann verwenden|'
        'warnung|warnungen|wichtig|überblick'
    ),
    'it': (
        'avvertenze|importante|istruzioni|limiti|obbligatorio|panoramica|passaggi|passi|'
        'principi|processo|quando usare|regola|regole|requisiti|sicurezza|vietato|vincoli'
    ),
    'nl': (
        'belangrijk|beperkingen|instructies|nooit|overzicht|principes|proces|regel|regels|'
        'stappen|veiligheid|vereisten|verplicht|waarschuwing|waarschuwingen|'
        'wanneer gebruiken'
    ),
    'id': (
        'aturan|batasan|instruksi|jangan|kapan digunakan|keamanan|keselamatan|langkah|'
        'langkah-langkah|larangan|penting|peringatan|petunjuk|prinsip|proses|ringkasan|'
        'wajib'
    ),
    'tr': (
        'adımlar|asla|genel bakış|güvenlik|ilkeler|kural|kurallar|kısıtlamalar|'
        'ne zaman kullanılır|süreç|talimatlar|uyarı|uyarılar|yasak|zorunlu|önemli'
    ),
    'pl': (
        'bezpieczeństwo|instrukcje|kiedy używać|kroki|nigdy|ograniczenia|ostrzeżenia|proces|'
        'przegląd|ważne|wymagane|wymagania|zasady'
    ),
    'ru': (
        'безопасность|важно|запрещено|инструкции|инструкция|когда использовать|никогда|'
        'обзор|обязательно|ограничения|правила|правило|предупреждение|предупреждения|'
        'принципы|процесс|требования|шаги'
    ),
    'uk': (
        "безпека|важливо|вимоги|коли використовувати|кроки|ніколи|обмеження|обов'язково|"
        'огляд|попередження|правила|принципи|процес|інструкції'
    ),
    'ar': (
        'إلزامي|الأمان|الخطوات|السلامة|القواعد|تحذير|تحذيرات|تعليمات|تنبيه|خطوات|قواعد|قيود|'
        'مبادئ|متى تستخدم|مطلوب|ممنوع|مهم|نظرة عامة'
    ),
    'hi': (
        'अनिवार्य|अवलोकन|कब उपयोग करें|कभी नहीं|चरण|चेतावनी|ज़रूरी|नियम|निर्देश|प्रक्रिया|'
        'महत्वपूर्ण|सावधानी|सिद्धांत|सीमाएँ|सुरक्षा'
    ),
    'ko': '개요|경고|규칙|금지|단계|사용 시기|안전|언제 사용|원칙|절차|제한|주의|중요|지침|필수',
    'zh': (
        '何时使用|使用场景|切勿|原则|原則|安全|必須|必须|概述|步驟|步骤|注意|'
        '注意事项|流程|禁止|規則|規範|规则|规范|說明|警告|说明|限制|須知'
    ),
    'ja': (
        'ルール|使うとき|使用するタイミング|制限|原則|安全|必須|'
        '手順|概要|注意|注意事項|流れ|禁止|規則|警告'
    ),
    'th': (
        'กฎ|ขั้นตอน|ข้อควรระวัง|ข้อจำกัด|ข้อบังคับ|ความปลอดภัย|คำเตือน|คำแนะนำ|ภาพรวม|สำคัญ|'
        'หลักการ|ห้าม|เมื่อใดควรใช้'
    ),
}
# Point 2b: a line naming something as a precondition holds a "make" word and a "first / missing"
# word together.
MAKE_WORDS: dict[str, str] = {
    'en': 'add|build|create|make|write',
    'vi': 'ghi|thêm|tạo|viết',
    'es': 'añade|crea|crear|cree|escribe',
    'pt': 'adicione|cria|criar|crie|escreva',
    'fr': 'ajoute|ajoutez|crée|créer|créez|écris|écrivez',
    'de': 'anlegen|erstelle|erstellen|erstellt|füge|lege|schreibe',
    'it': 'aggiungi|crea|creare|scrivi',
    'nl': 'aanmaken|maak|schrijf|voeg',
    'id': 'buat|membuat|tambahkan|tulis',
    'tr': 'ekle|oluştur|oluşturun|yaz',
    'pl': 'dodaj|napisz|stwórz|utwórz',
    'ru': 'добавь|напиши|создай|создайте|создать',
    'uk': 'створи|створити|створіть',
    'ar': 'أضف|أنشئ|إنشاء|اكتب',
    'hi': 'जोड़ें|बनाएँ|बनाएं|बनाओ|लिखें',
    'ko': '만들|생성|작성|추가',
    'zh': '创建|建立|新建|添加|編寫|编写',
    'ja': '作って|作る|作成|追加',
    'th': 'สร้าง|เขียน|เพิ่ม',
}
FIRST_WORDS: dict[str, str] = {
    'en': (
        "before|beforehand|does not exist|doesn't exist|first|missing|not exist|" 'not yet exist'
    ),
    'vi': 'chưa có|chưa tồn tại|trước',
    'es': 'antes|falta|no existe|primero',
    'pt': 'antes|falta|não existe|primeiro',
    'fr': "avant|d'abord|manquant|n'existe pas",
    'de': 'existiert nicht|fehlt|vorher|zuerst',
    'it': 'non esiste|prima',
    'nl': 'bestaat niet|eerst|ontbreekt|vooraf',
    'id': 'belum ada|dulu|terlebih dahulu|tidak ada',
    'tr': 'mevcut değil|yoksa|önce',
    'pl': 'najpierw|nie istnieje|wcześniej',
    'ru': 'заранее|не существует|нет|сначала',
    'uk': 'заздалегідь|не існує|спочатку',
    'ar': 'أولا|أولاً|غير موجود|قبل',
    'hi': 'पहले|मौजूद नहीं',
    'ko': '먼저|미리|없으면|존재하지 않',
    'zh': '不存在|之前|先|还没有',
    'ja': 'なければ|まだない|事前に|先に|存在しない',
    'th': 'ก่อน|ยังไม่มี|ไม่มี',
}

_ALWAYS_RE, _MAKE_RE, _FIRST_RE = map(_table_re, (RULE_HEADINGS, MAKE_WORDS, FIRST_WORDS))


@dataclass(slots=True)
class Unit:
    title: str
    level: int
    start: int  # first line of the unit
    end: int  # line after the unit
    parent: int = -1  # for a level-3 unit, the index of the level-2 unit holding it
    always: bool = False
    has_children: bool = False


def _content_start(lines: list[str]) -> int:
    """The line after a YAML frontmatter block, or 0 when there is none."""
    if not lines or lines[0].strip() != '---':
        return 0
    for number in range(1, len(lines)):
        if lines[number].strip() == '---':
            return number + 1
    return 0


def _headings(lines: list[str], begin: int) -> list[tuple[int, int, str]]:
    """(line, level, title) of every level-2 and level-3 heading outside code fences."""
    found = []
    fence_char = None
    for number, line in enumerate(lines[begin:], begin):
        fence = _CODE_FENCE.match(line)
        if fence:
            marker = fence.group(1)[0]
            if fence_char is None:
                fence_char = marker
            elif marker == fence_char:
                fence_char = None
        elif fence_char is None:
            heading = _MARKDOWN_HEADING.match(line)
            depth = len(heading.group(1)) if heading else 0
            if depth in (2, 3):
                found.append((number, depth, heading.group(2).strip()))
    return found


def parse(text: str) -> tuple[list[str], int, list[Unit]]:
    """(lines, end of the preamble, units).

    The preamble is everything up to the first level-2 heading, frontmatter and title included. A
    level-2 section with level-3 children turns into its own intro plus one unit per child.
    Headings inside code fences are ordinary text, as in Graphify's Markdown extractor and in
    Naota's notes.
    """
    lines = str(text or '').splitlines()
    headings = _headings(lines, _content_start(lines))
    preamble_end = next((line for line, level, _t in headings if level == 2), len(lines))
    headings = [heading for heading in headings if heading[0] >= preamble_end]
    starts = [line for line, _level, _title in headings] + [len(lines)]
    units = []
    section = -1
    for position, (line, level, title) in enumerate(headings):
        stop = starts[position + 1]
        if level == 2:
            units.append(Unit(title, 2, line, stop, always=bool(_ALWAYS_RE.search(fold(title)))))
            section = len(units) - 1
        elif section >= 0:
            holder = units[section]
            holder.has_children = True
            units.append(Unit(title, 3, line, stop, parent=section, always=holder.always))
    # When the alternatives are level-3 parts under one level-2 section, each level-2 section with
    # no parts of its own (when to use, steps, safety) is the frame around them: always loaded.
    # Found from the structure alone, so it works in any language.
    if any(unit.level == 2 and unit.has_children for unit in units):
        for unit in units:
            if unit.level == 2 and not unit.has_children:
                unit.always = True
    return lines, preamble_end, units


@dataclass(slots=True)
class Selection:
    text: str
    full_chars: int
    sent_chars: int
    loaded: list[str]
    left_out: list[tuple[str, int, int]]  # (title, first line, last line), counted from 1


def _unit_text(lines: list[str], unit: Unit) -> str:
    return '\n'.join(lines[unit.start : unit.end])


def _score(terms, spread, candidate_count, heading, body) -> float:
    total = 0.0
    for term in terms:
        rarity = math.log(1 + candidate_count / (1 + spread[term]))
        if any(same_word(term, word) for word in heading):
            total += 3 * rarity
        total += rarity * min(3, body.count(term)) / 3
    return total


def select(
    text: str, query: str, min_chars: int, learned: tuple[bool, set] | None = None
) -> Selection | None:
    """The sections of `text` this query needs, or None to load all of it (see the module docs)."""
    text = str(text or '')
    whole_from_now, learned_extra = learned or (False, set())
    if whole_from_now or len(text) < min_chars:
        return None
    lines, preamble_end, units = parse(text)
    candidates = [
        index
        for index, unit in enumerate(units)
        if not (unit.always or (unit.level == 2 and unit.has_children))
    ]
    if len(candidates) < 2:
        return None
    bodies = {index: words(_unit_text(lines, units[index])) for index in candidates}
    headings = {index: set(head_words(units[index].title)) for index in candidates}
    spread = Counter(word for index in candidates for word in set(bodies[index]))
    # Filler words in any language ("create", "please", "tạo", "crea", "作って") come out of the
    # skill itself: a word in more than half its parts separates them no better than chance.
    terms = [word for word in dict.fromkeys(words(query)) if spread[word] * 2 <= len(candidates)]
    if not terms:
        return None
    scores = {
        index: _score(terms, spread, len(candidates), headings[index], bodies[index])
        for index in candidates
    }
    winner = max(candidates, key=scores.__getitem__)
    best = scores[winner]
    # A task word in the winner's own heading is the one strong signal. Words that merely occur in
    # the text ("lúc", "mỗi", a date) are not enough to drop anything.
    titled = any(same_word(term, word) for term in terms for word in headings[winner])
    if best < MIN_SCORE or not titled:
        return None
    picked = {
        index for index in candidates if scores[index] > 0 and scores[index] >= KEEP_RATIO * best
    }
    if len(picked) > max(2, len(candidates) // 2):
        return None
    picked |= _needs(lines, units, candidates, picked)
    remembered = {fold(title) for title in learned_extra}
    picked |= {index for index in candidates if fold(units[index].title) in remembered}
    keep = picked | {index for index, unit in enumerate(units) if unit.always}
    # A picked part brings the intro of the section it sits in.
    keep |= {units[index].parent for index in keep if units[index].parent >= 0}
    order = sorted(keep)
    pieces = ['\n'.join(lines[:preamble_end])]
    pieces.extend(_unit_text(lines, units[index]) for index in order)
    body = '\n'.join(piece for piece in pieces if piece)
    if MAX_SHARE * len(text) <= len(body):
        return None
    skipped = [
        (units[index].title, units[index].start + 1, units[index].end)
        for index in candidates
        if index not in keep
    ]
    return Selection(body, len(text), len(body), [units[index].title for index in order], skipped)


def _asks_to_make_first(line: str) -> bool:
    folded = fold(line)
    return bool(_FIRST_RE.search(folded) and _MAKE_RE.search(folded))


def _needs(
    lines: list[str], units: list[Unit], candidates: list[int], picked: set[int]
) -> set[int]:
    """Candidates some picked part wants made first (point 2b).

    That is a line of the picked part holding a "make" word, a "first / missing" word, and the
    subject of another part, which is the first word of that part's heading ("Agent -> ..." ->
    agent).
    """
    named = {
        index: head_words(units[index].title) or words(units[index].title) for index in candidates
    }
    subjects = {index: found[0] for index, found in named.items() if found}
    required = set()
    for index in picked:
        own_subject = subjects.get(index)
        others = {
            other: subject
            for other, subject in subjects.items()
            if other not in picked and subject != own_subject
        }
        span = lines[units[index].start : units[index].end]
        for line in filter(_asks_to_make_first, span):
            line_words = set(words(line))
            required.update(
                other
                for other, subject in others.items()
                if any(same_word(subject, word) for word in line_words)
            )
    return required


def _match(units: list[Unit], asked: str) -> Unit | None:
    wanted = fold(asked).strip(' #')
    folded = [(fold(unit.title), unit) for unit in units] if wanted else []
    # Exact title first, then a title starting with it, then one containing it.
    hits = (
        unit
        for accepts in (str.__eq__, str.startswith, str.__contains__)
        for candidate, unit in folded
        if accepts(candidate, wanted)
    )
    return next(hits, None)


def resolve_title(text: str, title: str) -> str | None:
    """The full heading a model's `section=` refers to, ignoring accents and case (exact, then
    prefix, then substring)."""
    unit = _match(parse(text)[2], title)
    return None if unit is None else unit.title


def find_section(text: str, title: str) -> str | None:
    """One section's text, found like `resolve_title`. A top-level section brings everything
    nested under it."""
    lines, _preamble, units = parse(text)
    unit = _match(units, title)
    if unit is None:
        return None
    if unit.level != 2 or not unit.has_children:
        return _unit_text(lines, unit)
    later = [other.start for other in units if other.level == 2 and other.start > unit.start]
    return '\n'.join(lines[unit.start : later[0] if later else len(lines)])


def section_titles(text: str) -> list[str]:
    return [unit.title for unit in parse(text)[2]]


# ---------------------------------------------------------------------------- who gets it

_FLAG_WORDS = {
    **dict.fromkeys(('1', 'true', 'on', 'yes'), True),
    **dict.fromkeys(('0', 'false', 'off', 'no'), False),
}


def _flag(raw: object) -> bool | None:
    """True, False, or None when `raw` is neither an on word nor an off word."""
    return _FLAG_WORDS.get(str(raw).strip().lower())


def session_key() -> str:
    """This turn's owner chat session, or "" for no turn, a bot answering a customer, or a
    background job."""
    turn = {}
    with contextlib.suppress(Exception):
        import turn_context

        turn = turn_context.current() or {}
    if not turn.get('la_chu'):
        return ''
    return str(turn.get('session_id') or turn.get('chat_id') or '')


def _sections_settings():
    import config

    runtime = (config.read_settings() or {}).get('context_runtime') or {}
    return runtime.get('skill_sections') or {}


def _saving_enabled() -> bool:
    """False only when the tool result saving level is set to Off."""
    with contextlib.suppress(Exception):
        import tool_result_shaper

        return bool(tool_result_shaper.settings().get('on'))
    return True


def _basis_points() -> int:
    with contextlib.suppress(Exception):
        configured = _sections_settings()
        raw = configured.get('allocation_basis_points') if isinstance(configured, dict) else None
        if raw is not None:
            return max(0, min(10_000, int(raw)))
    return DEFAULT_BASIS_POINTS


def assigned(key: str) -> bool:
    """Whether this chat session gets selective loading: the canary share plus the switches."""
    forced = _flag(os.getenv('NAOTA_SKILL_SECTIONS', ''))
    if forced is False or not key or not _saving_enabled():
        return False
    return forced is True or _bucket(key) < _basis_points()


def _bucket(key: str) -> int:
    """Stable 0..9999 slot of a session key, so a session keeps its canary group."""
    seed = f'{SALT}|{key}'.encode('utf-8', errors='replace')
    return int.from_bytes(hashlib.sha256(seed).digest()[:8], 'big') % 10_000


_OPT_IN_LINE = re.compile(r"^sections:\s*[\"']?select[\"']?\s*$", re.M)


def _frontmatter_opts_in(text: str) -> bool:
    closing = text.find('\n---', 3) if text.startswith('---') else -1
    return closing > 0 and bool(_OPT_IN_LINE.search(text[:closing]))


def opted_in(name: str, text: str) -> bool:
    """Whether Naota may split this skill (point 0 of the module docs)."""
    skill = str(name or '')
    if skill in MENU_SKILLS or _frontmatter_opts_in(str(text or '')):
        return True
    listed = None
    with contextlib.suppress(Exception):
        configured = _sections_settings()
        listed = configured.get('skills') if isinstance(configured, dict) else None
    return isinstance(listed, list) and skill in {str(entry) for entry in listed}


# ---------------------------------------------------------------------------- learning from use

_learning_lock = threading.Lock()
# Selective loads still waiting for follow-up fetches, by (kind, name, session).
_open_loads: dict[tuple, dict] = {}


def _state_folder() -> Path:
    with contextlib.suppress(Exception):
        from config import STATE_DIR

        return Path(STATE_DIR)
    return Path(os.getenv('NAOTA_STATE_DIR') or '.')


def _learning_file() -> Path:
    return _state_folder() / 'section_learning.json'


def _read_learning() -> dict:
    stored = None
    with contextlib.suppress(OSError, ValueError):
        stored = json.loads(_learning_file().read_text(encoding='utf-8'))
    return stored if isinstance(stored, dict) else {}


def _write_learning(entries: dict) -> None:
    overflow = len(entries) - LEARN_MAX_KEYS
    if overflow > 0:
        oldest_first = sorted(entries, key=lambda name: entries[name].get('ts', 0))
        for name in oldest_first[:overflow]:
            entries.pop(name, None)
    target = _learning_file()
    staging = target.with_suffix('.json.tmp')
    with contextlib.suppress(OSError):
        staging.write_text(json.dumps(entries, ensure_ascii=False), encoding='utf-8')
        os.replace(staging, target)


def _fresh_entry() -> dict:
    return {'loads': 0, 'extra': {}, 'heavy': 0, 'full': False}


def text_key(kind: str, name: str, text: str) -> str:
    digest = hashlib.sha1(str(text).encode('utf-8', 'replace')).hexdigest()
    return f'{kind}:{name}:{digest[:12]}'


def learned(key: str) -> tuple[bool, set]:
    """(load whole from now on, titles to load up front) for one skill text."""
    with _learning_lock:
        entry = _read_learning().get(key) or {}
    counts = entry.get('extra') or {}
    up_front = {title for title, turns in counts.items() if int(turns) >= LEARN_MIN_TURNS}
    return bool(entry.get('full')), up_front


def note_load(kind: str, name: str, key: str, session: str) -> None:
    with _learning_lock:
        entries = _read_learning()
        entry = entries.setdefault(key, _fresh_entry())
        entry['loads'] = int(entry.get('loads') or 0) + 1
        entry['ts'] = time.time()
        _write_learning(entries)
        moment = time.time()
        for slot in [s for s, load in _open_loads.items() if moment - load['ts'] > OPEN_LOAD_TTL_S]:
            _open_loads.pop(slot, None)
        _open_loads[(kind, name, session)] = dict(key=key, titles=set(), ts=moment, heavy=False)


def note_fetch(kind: str, name: str, session: str, title: str) -> None:
    """After a selective load in this session the model asked for more: one section (`title`) or
    everything ("*")."""
    wanted = '*' if title == '*' else str(title or '').strip()
    with _learning_lock:
        load = _open_loads.get((kind, name, session))
        live = load is not None and time.time() - load['ts'] <= OPEN_LOAD_TTL_S
        if live and wanted and wanted not in load['titles']:
            _record_fetch(load, wanted)


def _record_fetch(load: dict, wanted: str) -> None:
    """Count one follow-up fetch of `wanted` against an open selective load (lock held)."""
    load['titles'].add(wanted)
    whole = wanted == '*'
    entries = _read_learning()
    entry = entries.setdefault(load['key'], _fresh_entry())
    if not whole:
        extra = entry['extra']
        extra[wanted] = int(extra.get(wanted) or 0) + 1
    # A turn turns heavy at most once: on the whole skill, or on a second extra part.
    if not load['heavy'] and (whole or len(load['titles']) >= 2):
        load['heavy'] = True
        entry['heavy'] = int(entry.get('heavy') or 0) + 1
        if entry['heavy'] >= LEARN_MIN_TURNS:
            entry['full'] = True
    entry['ts'] = time.time()
    _write_learning(entries)


# ---------------------------------------------------------------------------- the callers


def _meter(tool_name: str, chosen: Selection) -> None:
    """Report the characters saved to the tool result meter; a meter failure never matters."""
    with contextlib.suppress(Exception):
        import tool_result_reuse

        tool_result_reuse.note_saving('sections', tool_name, chosen.full_chars, chosen.sent_chars)


def for_skill(
    name: str,
    text: str,
    task: str = '',
    question: str | None = None,
    session: str | None = None,
    tool: str = 'naota_use_skill',
) -> str | None:
    """The chosen parts of a skill, framed by a header and the list of parts left out, or None to
    load the skill whole."""
    if session is None:
        session = session_key()
    if not opted_in(name, text) or not assigned(session):
        return None
    request = QUESTION.get() if question is None else question
    query = ' '.join(part for part in (str(task or ''), str(request)) if part)
    key = text_key('skill', name, text)
    chosen = select(text, query, SKILL_MIN_CHARS, learned(key))
    if chosen is None:
        return None
    note_load('skill', name, key, session)
    _meter(tool, chosen)
    left_out = '; '.join(f'"{title}"' for title, _first, _last in chosen.left_out)
    return (
        f'[Naota loaded the parts of skill `{name}` that match this task '
        f'({chosen.sent_chars:,} of {chosen.full_chars:,} characters): its rules and steps, plus '
        'the sections the task names. The other parts are listed at the end.]\n\n'
        f'{chosen.text}'
        f'\n\n[Other parts of this skill, not loaded: {left_out}. If the task needs one, call '
        f'naota_use_skill(name="{name}", section="<title>"), or full=true for the whole skill.]'
    )
