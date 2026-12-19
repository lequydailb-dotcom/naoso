"""Say English words the Vietnamese way: "GitHub Actions" becomes "gít hắp ác sừn".

Two callers need this:
  1. Reading answers aloud (/tts). A Vietnamese answer often carries English words. A Vietnamese
     voice reading "GitHub" by its letters is hard to follow, and a multilingual voice gives the
     Vietnamese part a foreign accent. So English words are rewritten the way a Vietnamese
     speaker says them ("Micro" is "mi cờ rô", "Emma" is "em ma") and the whole sentence keeps
     the ONE voice the owner picked. Stitching two voices into one sentence was tried and
     dropped: it sounded wrong, and owners who picked another voice still heard Hoài My.
  2. Checking what the microphone heard (voice_brain.safe_transcript_rewrite). Speech to text
     writes "GitHub Actions" as "huyết áp Action"; the voice brain repairs it, but a sound check
     based on English SPELLING then refused the repair. Comparing the Vietnamese way of saying
     the word lets the two agree.

How one word is respelled, first match wins:
  - TU_DIEN: common words written out by hand the way Vietnamese people say them.
  - An all-caps abbreviation is read letter by letter with Vietnamese letter names (VPS is
    "vi pi ét").
  - The CMU pronouncing dictionary (BSD-licensed data from Carnegie Mellon, stored under
    data_phien_am/; the PyPI `cmudict` package is avoided because its code is GPL) gives ARPAbet
    phonemes, which are then turned into Vietnamese syllables. A camelCase word (OpenRouter) is
    looked up one part at a time.
  - Otherwise the phonemes are guessed from the spelling with a few plain rules.

From phonemes to syllables: every vowel opens a syllable; only finals Vietnamese has survive
(p t c ch m n ng nh); each extra consonant at the front of a cluster becomes its own "cờ"-like
syllable, as Vietnamese speakers say "micro" as "mi cờ rô". Tones: a syllable closed by p, t, c
or ch takes sắc, a reduced vowel or an inserted syllable takes huyền ("sừn", "cờ"), the rest stay
level.

Nothing here touches the network or the settings.
"""

from __future__ import annotations

import gzip
import re
import threading
import unicodedata
from array import array
from pathlib import Path

# ======================================================================================
# Telling English words apart inside a Vietnamese sentence
# ======================================================================================

# A Vietnamese syllable written without diacritics is an onset (longest spelling first, and the
# empty onset last) followed by one of these rhymes. "đ" carries a mark, so it never shows here.
_VI_ONSETS = (
    'ngh',
    'ng',
    'nh',
    'ch',
    'gh',
    'gi',
    'kh',
    'ph',
    'qu',
    'th',
    'tr',
    *'bcdghklmnprstvx',
    '',
)
_VI_RHYMES = frozenset(
    (
        'a ac ach ai am an ang anh ao ap at au ay e ec em en eng eo ep et i ia ich im in inh ip it '
        'iu o oa oac oach oai oam oan oang oanh oao oap oat oay oc oe oen oeo oet oi om on ong ooc '
        'oong op ot u ua uc ui um un ung up ut uy uya uych uyn uynh uyp uyt y'
    ).split()
)

# Short English words that look like an unmarked Vietnamese syllable; real Vietnamese text always
# writes those with a mark ("chát", "tốp", "ít"). Words that are genuine Vietnamese without any
# mark stay OUT of this list: "to" (chữ to), "in" (in hoá đơn), "no" (ăn no), "so" (so sánh),
# "do" (do đó), "pin" (sạc pin).
_SHORT_ENGLISH = frozenset(
    ('chat', 'top', 'tip', 'map', 'cap', 'ping', 'bin', 'hi', 'ok', 'up', 'at', 'it', 'by')
)

# A word is a run of letters, optionally joined by apostrophes ("don't", "it’s").
_WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*", re.U)


def _words(text) -> list:
    return [hit.group(0) for hit in _WORD.finditer(str(text or ''))]


def _is_unmarked_vietnamese(word: str) -> bool:
    lowered = word.lower()
    for onset in _VI_ONSETS:
        if lowered.startswith(onset) and lowered[len(onset) :] in _VI_RHYMES:
            return True
    return False


def la_tu_tieng_anh(w: str) -> bool:
    """Whether a letters-only word is English. Any Vietnamese mark rules English out."""
    if not w or not w.isascii():
        return False
    return (
        (len(w) > 1 and w.isupper())  # VPS, API, MCP
        or any(letter.isupper() for letter in w[1:])  # GitHub, OpenRouter, iPhone
        or w.lower() in _SHORT_ENGLISH
        or not _is_unmarked_vietnamese(w)
    )


def co_tieng_viet(text: str) -> bool:
    """Whether some word carries a Vietnamese mark; a Vietnamese answer always has one."""
    return any(not word.isascii() for word in _words(text))


# ======================================================================================
# Hand-written spellings and letter names
# ======================================================================================

# The way Vietnamese ears know these words, keyed in lower case. Checked before CMU on purpose:
# CMU gives the CORRECT English sound, this table gives the FAMILIAR one ("model" is "mô đồ",
# not "ma đồ"). Add a word here whenever the speaker says one strangely.
TU_DIEN = {
    # Brands and products
    'github': 'ghít hắp',
    'gmail': 'gi meo',
    'google': 'gu gồ',
    'facebook': 'phây búc',
    'youtube': 'diu túp',
    'tiktok': 'tíc tóc',
    'zalo': 'da lô',
    'telegram': 'te lơ gam',
    'naota': 'na ô ta',
    'chatgpt': 'chát gi pi ti',
    'openai': 'ô pừn ây ai',
    'claude': 'cờ lốt',
    'gemini': 'giem mi nai',
    'groq': 'gờ rốc',
    'grok': 'gờ rốc',
    'deepseek': 'đíp xíc',
    'codex': 'cô đéc',
    'antigravity': 'en ti gra vi ti',
    'hostinger': 'hốt tinh gơ',
    'composio': 'com pô si ô',
    'anthropic': 'en thờ rô pích',
    'shopify': 'sốp pi phai',
    'webflow': 'quép phờ lâu',
    'watchtower': 'oát tao ơ',
    'openrouter': 'ô pừn rao tờ',
    'ollama': 'ô la ma',
    'pancake': 'pen kếch',
    'webcake': 'quép kếch',
    'botcake': 'bót kếch',
    'iphone': 'ai phôn',
    'windows': 'uyn đâu',
    'mac': 'mác',
    'linux': 'li nút',
    'docker': 'đốc cơ',
    'chrome': 'cờ rôm',
    'notion': 'nâu sừn',
    'excel': 'ếch xeo',
    'word': 'uốt',
    # Everyday words
    'action': 'ác sừn',
    'actions': 'ác sừn',
    'micro': 'mi cờ rô',
    'emma': 'em ma',
    'email': 'i meo',
    'emails': 'i meo',
    'ok': 'ô kê',
    'okay': 'ô kê',
    'video': 'vi đi ô',
    'live': 'lai',
    'livestream': 'lai sờ trim',
    'inbox': 'in bóc',
    'content': 'con ten',
    'marketing': 'ma két tinh',
    'ads': 'át',
    'landing': 'len đinh',
    'page': 'pết',
    'online': 'on lai',
    'offline': 'óp lai',
    'link': 'linh',
    'ai': 'ây ai',
    # Software words
    'model': 'mô đồ',
    'models': 'mô đồ',
    'server': 'sơ vờ',
    'dashboard': 'đát bót',
    'workflow': 'uốc phờ lâu',
    'workflows': 'uốc phờ lâu',
    'deploy': 'đi pờ lôi',
    'commit': 'cơ mít',
    'push': 'pút',
    'pull': 'pun',
    'request': 'ri quét',
    'merge': 'mơ giờ',
    'main': 'mên',
    'branch': 'bờ ren',
    'bug': 'bắc',
    'log': 'lóc',
    'logs': 'lóc',
    'token': 'tô cừn',
    'tokens': 'tô cừn',
    'prompt': 'pờ rôm',
    'agent': 'ây giần',
    'agents': 'ây giần',
    'skill': 'sờ kiu',
    'skills': 'sờ kiu',
    'test': 'tét',
    'file': 'phai',
    'files': 'phai',
    'folder': 'phôn đờ',
    'web': 'quép',
    'website': 'quép sai',
    'app': 'áp',
    'apps': 'áp',
    'plugin': 'pờ lấc gin',
    'plugins': 'pờ lấc gin',
    'hub': 'hắp',
    'setup': 'sét ắp',
    'update': 'ắp đết',
    'upload': 'ắp lốt',
    'download': 'đao lốt',
    'pdf': 'pi đi ép',
    'kanban': 'can ban',
    'loop': 'lúp',
    'cron': 'cờ ron',
    'webhook': 'quép húc',
    'mcp': 'em xi pi',
    'vps': 'vi pi ét',
    'api': 'ây pi ai',
}

# Vietnamese names of the Latin letters, for spelling abbreviations out.
CHU_CAI = {
    'a': 'ây',
    'b': 'bi',
    'c': 'xi',
    'd': 'đi',
    'e': 'i',
    'f': 'ép',
    'g': 'gi',
    'h': 'ết',
    'i': 'ai',
    'j': 'giây',
    'k': 'cây',
    'l': 'eo',
    'm': 'em',
    'n': 'en',
    'o': 'âu',
    'p': 'pi',
    'q': 'kiu',
    'r': 'a',
    's': 'ét',
    't': 'ti',
    'u': 'diu',
    'v': 'vi',
    'w': 'đắp bờ liu',
    'x': 'ích',
    'y': 'oai',
    'z': 'dét',
}

# ======================================================================================
# CMU dictionary. The unpacked file stays one bytes object searched by halving over the line
# starts: a Python dict of its ~124 thousand words would cost tens of MB on a small VPS.
# ======================================================================================

_CMU_FILE = Path(__file__).parent / 'data_phien_am' / 'cmudict.txt.gz'
_cmu_lock = threading.Lock()
# None until the first lookup; then (text, line starts), or False when the file cannot be read.
_cmu = None


def _line_starts(blob: bytes) -> array:
    starts = array('I', [0])
    newline = blob.find(b'\n')
    while 0 <= newline < len(blob) - 1:
        starts.append(newline + 1)
        newline = blob.find(b'\n', newline + 1)
    return starts


def _cmu_index():
    global _cmu
    if _cmu is None:
        with _cmu_lock:
            if _cmu is None:
                try:
                    blob = gzip.decompress(_CMU_FILE.read_bytes())
                    _cmu = (blob, _line_starts(blob))
                except Exception:
                    _cmu = False
    return _cmu


def tra_cmu(tu: str):
    """The ARPAbet phonemes (stress digits included) of a word, or None when CMU lacks it."""
    index = _cmu_index()
    if not index:
        return None
    blob, starts = index
    wanted = tu.lower().encode('ascii', 'ignore')
    if not wanted:
        return None

    def headword(row: int) -> bytes:
        begin = starts[row]
        return blob[begin : blob.index(b'\t', begin)]

    # Lower bound: the first line whose headword is not smaller than the wanted word.
    low, high = 0, len(starts)
    while low < high:
        middle = (low + high) // 2
        if headword(middle) < wanted:
            low = middle + 1
        else:
            high = middle
    if low == len(starts) or headword(low) != wanted:
        return None
    tab = blob.index(b'\t', starts[low])
    return blob[tab + 1 : blob.index(b'\n', tab)].decode().split()


# ======================================================================================
# Guessing phonemes from spelling, for words CMU does not know. Rough, but enough to be
# recognisable.
# ======================================================================================

# Spelling -> phonemes, tried in this order, so longer spellings must come before their prefixes.
_SPELLING_SOUNDS = (
    ('tion', 'SH AH0 N'),
    ('sion', 'ZH AH0 N'),
    ('igh', 'AY1'),
    ('ph', 'F'),
    ('sh', 'SH'),
    ('ch', 'CH'),
    ('th', 'TH'),
    ('ck', 'K'),
    ('ng', 'NG'),
    ('qu', 'K W'),
    ('oo', 'UW1'),
    ('ee', 'IY1'),
    ('ea', 'IY1'),
    ('ai', 'EY1'),
    ('ay', 'EY1'),
    ('ou', 'AW1'),
    ('ow', 'OW1'),
    ('oa', 'OW1'),
    ('oi', 'OY1'),
    ('oy', 'OY1'),
    ('au', 'AO1'),
    ('aw', 'AO1'),
    ('er', 'ER0'),
    ('ar', 'AA1'),
    ('or', 'AO1'),
    ('ir', 'ER1'),
    ('ur', 'ER1'),
    ('a', 'AE1'),
    ('e', 'EH1'),
    ('i', 'IH1'),
    ('o', 'AA1'),
    ('u', 'AH1'),
    ('y', 'IY0'),
    ('b', 'B'),
    ('c', 'K'),
    ('d', 'D'),
    ('f', 'F'),
    ('g', 'G'),
    ('h', 'HH'),
    ('j', 'JH'),
    ('k', 'K'),
    ('l', 'L'),
    ('m', 'M'),
    ('n', 'N'),
    ('p', 'P'),
    ('r', 'R'),
    ('s', 'S'),
    ('t', 'T'),
    ('v', 'V'),
    ('w', 'W'),
    ('x', 'K S'),
    ('z', 'Z'),
)


def _sounds_at(letters: str, pos: int):
    """(phonemes, letters used) for the spelling starting at `pos`; ([], 1) skips one letter."""
    if letters[pos] == 'c' and letters[pos + 1 : pos + 2] in ('e', 'i', 'y'):
        return ['S'], 1  # soft c: "ce", "ci", "cy"
    for spelling, sounds in _SPELLING_SOUNDS:
        if letters.startswith(spelling, pos):
            return sounds.split(), len(spelling)
    return [], 1


def doan_am_vi(tu: str) -> list:
    letters = re.sub('[^a-z]', '', tu.lower())
    if len(letters) > 3 and letters[-1] == 'e' and letters[-2] not in 'aeiouy':
        letters = letters[:-1]  # the silent final e
    guessed = []
    pos = 0
    while pos < len(letters):
        sounds, used = _sounds_at(letters, pos)
        guessed.extend(sounds)
        pos += used
    # One primary stress per word, on its first stressed vowel; later ones drop to unstressed.
    stressed_once = False
    result = []
    for phone in guessed:
        if phone[-1].isdigit() and phone[-1] != '0':
            phone = phone[:-1] + ('0' if stressed_once else '1')
            stressed_once = True
        result.append(phone)
    return result


# ======================================================================================
# ARPAbet phonemes -> Vietnamese syllables
# ======================================================================================

_VOWELS = frozenset(
    ('AA', 'AE', 'AH', 'AO', 'AW', 'AY', 'EH', 'ER', 'EY', 'IH', 'IY', 'OW', 'OY', 'UH', 'UW')
)
# How each consonant is written when it opens a Vietnamese syllable. W has no letter of its own.
_ONSET_LETTERS = {
    'B': 'b',
    'CH': 'ch',
    'D': 'đ',
    'DH': 'đ',
    'F': 'ph',
    'G': 'g',
    'HH': 'h',
    'JH': 'gi',
    'K': 'c',
    'L': 'l',
    'M': 'm',
    'N': 'n',
    'NG': 'ng',
    'P': 'p',
    'R': 'r',
    'S': 's',
    'SH': 's',
    'T': 't',
    'TH': 'th',
    'V': 'v',
    'W': '',
    'Y': 'd',
    'Z': 'd',
    'ZH': 'gi',
}
# English consonants Vietnamese can end a syllable with, and the letter used. Anything else is
# dropped at the end of a word, or becomes "t" in the middle when it is a hissing sound
# ("dashboard" is "đát bót").
_CODA_LETTERS = {
    'P': 'p',
    'B': 'p',
    'T': 't',
    'D': 't',
    'K': 'c',
    'G': 'c',
    'M': 'm',
    'N': 'n',
    'NG': 'ng',
}
_HISSING = frozenset(('S', 'Z', 'SH', 'ZH', 'CH', 'JH', 'TH', 'DH'))
# Short vowels: when stressed, the following consonant is heard twice ("Emma" is "em ma").
_SHORT_VOWELS = frozenset(('AE', 'EH', 'IH', 'UH'))
# Diphthongs already end in a glide, so they take no final consonant.
_DIPHTHONGS = frozenset(('AY', 'OY', 'AW', 'EY', 'OW'))
# Pairs that may open the next syllable when a cluster sits between two vowels. Nothing with S:
# "customer" is "cát tờ mờ", the S closes the syllable before it.
_MIDWORD_ONSETS = frozenset(
    (
        ('P', 'L'),
        ('P', 'R'),
        ('B', 'L'),
        ('B', 'R'),
        ('K', 'L'),
        ('K', 'R'),
        ('G', 'L'),
        ('G', 'R'),
        ('F', 'L'),
        ('F', 'R'),
        ('T', 'R'),
        ('D', 'R'),
        ('TH', 'R'),
        ('K', 'W'),
    )
)
_REDUCED = ('AH', 'ER')

_TONE_MARKS = {'sac': '\u0301', 'huyen': '\u0300', 'ngang': ''}
_VI_VOWEL_LETTERS = 'aăâeêioôơuưy'

_NUCLEUS = {
    'ER': 'ơ',
    'AA': 'a',
    'AE': 'a',
    'AO': 'o',
    'AW': 'ao',
    'AY': 'ai',
    'EH': 'e',
    'EY': 'ây',
    'IH': 'i',
    'IY': 'i',
    'OW': 'ô',
    'OY': 'ôi',
}


def _bare(phone: str) -> str:
    return phone.rstrip('012')


def _nucleus(vowel: str, stress: str, coda: str) -> str:
    """The vowel part of the rhyme, before any tone mark."""
    if vowel == 'AH':
        if stress == '0':
            return 'ư' if coda else 'ơ'
        return 'ă' if coda else 'a'
    return _NUCLEUS.get(vowel, 'u')  # UH and UW


def _place_tone(syllable: str, tone: str) -> str:
    """Put the tone mark on the vowel that carries it, in the newer style (hoà, thuý)."""
    mark = _TONE_MARKS[tone]
    if not mark:
        return syllable
    slots = [pos for pos, letter in enumerate(syllable) if letter in _VI_VOWEL_LETTERS]
    # In "gi" and "qu" the vowel letter belongs to the onset: "giờ", never "gìơ".
    if len(slots) > 1 and slots[0] == 1 and syllable[:2] in ('gi', 'qu'):
        slots = slots[1:]
    if not slots:
        return syllable
    hatted = [pos for pos in slots if syllable[pos] in 'ăâêôơư']
    if hatted:
        target = hatted[-1] if syllable[hatted[-1]] == 'ơ' else hatted[0]
    elif len(slots) == 1:
        target = slots[0]
    else:
        closed = slots[-1] < len(syllable) - 1
        glide_first = syllable[slots[0] : slots[0] + 2] in ('oa', 'oe', 'uy')
        target = slots[-1] if closed or glide_first else slots[0]
    return unicodedata.normalize('NFC', syllable[: target + 1] + mark + syllable[target + 1 :])


# Vietnamese spelling of an onset before a front vowel: (new spelling, letters that trigger it).
_FRONT_VOWEL_ONSETS = {
    'c': ('k', 'eêiy'),
    'g': ('gh', 'eêi'),
    'ng': ('ngh', 'eêi'),
    'gi': ('g', ('i',)),  # "gi" + "in" is written "gin"
}


def _spell_onset(onset: str, rhyme: str) -> str:
    rule = _FRONT_VOWEL_ONSETS.get(onset)
    if rule is not None and rhyme[:1] in rule[1]:
        return rule[0]
    return onset


def _join_rhyme(nucleus: str, coda: str) -> str:
    """Nucleus plus final, spelled the Vietnamese way (ic -> ich, ing -> inh)."""
    if coda and nucleus[-1:] in ('i', 'y', 'ê'):
        coda = {'ng': 'nh', 'c': 'ch'}.get(coda, coda)
    return nucleus + coda


def _bare_consonant(phone: str) -> str:
    """A consonant with no vowel of its own gets "ờ": K is "cờ", P is "pờ", W is "uờ"."""
    return (_ONSET_LETTERS.get(phone) or 'u') + 'ờ'


def _split_onset(cluster) -> tuple:
    """Consonants before a vowel -> (inserted syllables, onset letters, glide "w"/"y"/None).

    Vietnamese speakers break an English cluster by giving the leading consonants an "ờ" each
    ("micro" is "mi cờ rô"); "tr" and "qu" exist in Vietnamese, so they stay whole ("street" is
    "sờ trít", "quick" is "quých").
    """
    consonants = list(cluster)
    glide = None
    if len(consonants) > 1 and consonants[-1] == 'Y':
        consonants.pop()
        glide = 'y'  # "computer": P Y UW is "piu"
    if not consonants:
        return [], '', glide
    for pair, letters in ((['K', 'W'], 'qu'), (['T', 'R'], 'tr')):
        if consonants[-2:] == pair:
            return [_bare_consonant(c) for c in consonants[:-2]], letters, glide
    *leading, last = consonants
    inserted = [_bare_consonant(c) for c in leading]
    if last in ('W', 'Y'):
        return inserted, '', last.lower()
    return inserted, _ONSET_LETTERS.get(last, ''), glide


def _coda_for(consonant: str):
    """The final a consonant gives a syllable in the middle of a word, or None if it gives none."""
    if consonant == 'L':
        return 'L'
    if consonant in _CODA_LETTERS:
        return _CODA_LETTERS[consonant]
    if consonant in _HISSING:
        return 't'
    return 'p' if consonant in ('F', 'V') else None


def _word_final_coda(tail: list, vowel: str, stress: str) -> str:
    """The final of the last syllable, from the consonants after the last vowel."""
    if not tail:
        return ''
    first = tail[0]
    second = tail[1] if len(tail) > 1 else None
    if first == 'L':
        return 'L'
    if first in _CODA_LETTERS:
        return _CODA_LETTERS[first]
    if second in _CODA_LETTERS and (first in _HISSING or first == 'R'):
        return _CODA_LETTERS[second]  # "test" S T and "art" R T both end in t
    if first in _HISSING and stress != '0' and vowel in _SHORT_VOWELS | {'AH', 'AA', 'AO'}:
        return 't'  # "pass" is "pát", "dash" is "đát"
    return ''


def _split_between(between: list, vowel: str, stress: str) -> tuple:
    """Share the consonants between two vowels -> (final of this syllable, onset of the next).

    The next syllable takes the longest tail that can open a syllable; this one takes its final
    from the first remaining consonant that has a Vietnamese final.
    """
    if not between:
        return '', []
    cut = len(between) - 1
    if len(between) > 1 and between[-1] == 'Y':
        cut -= 1
        if cut > 0 and (between[cut - 1], between[cut]) in _MIDWORD_ONSETS:
            cut -= 1
    elif len(between) > 1 and (between[-2], between[-1]) in _MIDWORD_ONSETS:
        cut -= 1
    kept, handed_on = between[:cut], between[cut:]
    coda = next((found for found in map(_coda_for, kept) if found), '')
    doubled = (
        not kept
        and len(handed_on) == 1
        and stress == '1'
        and vowel in _SHORT_VOWELS
        and handed_on[0] in _CODA_LETTERS
        and handed_on[0] != 'NG'
    )
    if doubled:
        coda = _CODA_LETTERS[handed_on[0]]  # "Emma" is "em ma"
    return coda, handed_on


def _l_final(nucleus: str, vowel: str, stress: str) -> tuple:
    """Vietnamese has no final L: (nucleus, final) to use instead."""
    if vowel in ('EH', 'EY'):
        return 'eo', ''
    if vowel in _DIPHTHONGS:
        return nucleus, ''
    if stress == '0' and vowel in _REDUCED:
        return 'ô', ''  # "model" is "mô đồ"
    return nucleus, 'n'


def _with_glide(nucleus: str, glide) -> str:
    if glide == 'w':
        rounded = {'a': 'oa', 'ă': 'oă', 'e': 'oe', 'i': 'uy', 'ơ': 'uơ', 'ư': 'uơ'}
        if nucleus in rounded:
            return rounded[nucleus]
        return nucleus if nucleus[:1] in 'uôo' else 'u' + nucleus
    if glide == 'y':
        return {'u': 'iu', 'ô': 'iô', 'ơ': 'iơ'}.get(nucleus, nucleus)
    return nucleus


def _build_syllable(onset, glide, vowel, stress, coda, aa_as_o) -> str:
    if vowel in _DIPHTHONGS and coda not in ('', 'L'):
        coda = ''
    nucleus = 'o' if vowel == 'AA' and aa_as_o else _nucleus(vowel, stress, coda)
    if coda == 'L':
        nucleus, coda = _l_final(nucleus, vowel, stress)
    nucleus = _with_glide(nucleus, glide)
    if onset == 'qu' and nucleus.startswith('i'):
        nucleus = 'y' + nucleus[1:]  # "qui" is written "quy"
    rhyme = _join_rhyme(nucleus, coda)
    if coda in ('p', 't', 'c') or rhyme.endswith('ch'):
        tone = 'sac'
    elif stress == '0' and vowel in _REDUCED:
        tone = 'huyen'
    else:
        tone = 'ngang'
    return _place_tone(_spell_onset(onset, rhyme) + rhyme, tone)


def am_vi_sang_viet(am_vi: list, chu: str = '') -> str:
    """ARPAbet phonemes -> Vietnamese syllables joined by spaces.

    `chu`, the original spelling, is optional. It only decides whether AA is said "o": when the
    word is written with an o ("python" is "pai thon", "product" is "pờ ro đức"), since
    Vietnamese speakers follow the letters.
    """
    phones = [phone for phone in am_vi if phone]
    vowel_positions = [pos for pos, phone in enumerate(phones) if _bare(phone) in _VOWELS]
    if not vowel_positions:
        return ' '.join(_bare_consonant(_bare(phone)) for phone in phones)
    spelling = chu.lower()
    aa_as_o = 'o' in spelling and 'a' not in spelling
    inserted, onset, glide = _split_onset(phones[: vowel_positions[0]])
    syllables = list(inserted)
    last_index = len(vowel_positions) - 1
    for nth, pos in enumerate(vowel_positions):
        vowel = _bare(phones[pos])
        stress = phones[pos][-1] if phones[pos][-1].isdigit() else '1'
        if nth == last_index:
            coda = _word_final_coda(phones[pos + 1 :], vowel, stress)
            syllables.append(_build_syllable(onset, glide, vowel, stress, coda, aa_as_o))
            break
        between = phones[pos + 1 : vowel_positions[nth + 1]]
        coda, next_cluster = _split_between(between, vowel, stress)
        syllables.append(_build_syllable(onset, glide, vowel, stress, coda, aa_as_o))
        inserted, onset, glide = _split_onset(next_cluster)
        syllables.extend(inserted)
    return ' '.join(syllables)


# ======================================================================================
# Public entry points
# ======================================================================================


def _split_camel(word: str) -> list:
    """ "OpenRouter" -> ["Open", "Router"], "GitHub" -> ["Git", "Hub"]; "iPhone" stays whole."""
    parts = re.findall(r'[A-Z]?[a-z]+|[A-Z]+(?![a-z])', word)
    return parts if len(parts) > 1 else [word]


def doc_tu(tu: str) -> str:
    """How a Vietnamese speaker says one English word."""
    key = tu.lower().replace('’', "'")
    known = TU_DIEN.get(key)
    if known is not None:
        return known
    if len(tu) > 1 and tu.isupper() and tu.isalpha():
        return ' '.join(CHU_CAI.get(letter, letter) for letter in tu.lower())
    if len(tu) == 1:
        return CHU_CAI.get(key, key)
    phonemes = tra_cmu(key)
    if phonemes:
        return am_vi_sang_viet(phonemes, tu)
    parts = _split_camel(tu)
    if len(parts) > 1:
        return ' '.join(doc_tu(part) for part in parts)
    if key.endswith("'s"):
        phonemes = tra_cmu(key[:-2])
        if phonemes:
            return am_vi_sang_viet(phonemes, tu)
    return am_vi_sang_viet(doan_am_vi(key), tu)


# Little English words that never stand alone in Vietnamese. Deliberately missing: "to", "in",
# "do", "so", "no", "an", "a", "me", "he" ("chữ to", "in hoá đơn", "do đó", "so sánh", "ăn no").
ENGLISH_MARKERS = frozenset(
    (
        'the is are was were been will would can could should does did have has had not of for '
        'with from and but if than then that this these those there here you your yours we our '
        "they their them it's its i'm i've i'll don't doesn't can't what when where why how who "
        'which please just also very about into over'
    ).split()
)


def is_english_text(text: str) -> bool:
    """Whether a message is written in English, judged over the WHOLE message: an English answer
    that names a Vietnamese page ("Open the Hội thoại page") stays English, and a Vietnamese
    answer full of product names ("Bật Dark Mode trong Settings") stays Vietnamese."""
    tokens = _words(text)
    marked = sum(1 for token in tokens if not token.isascii())
    markers = sum(1 for token in tokens if token.lower().replace('’', "'") in ENGLISH_MARKERS)
    return markers >= 2 and markers >= marked


def _say_match(hit) -> str:
    word = hit.group(0)
    if not la_tu_tieng_anh(word):
        return word
    try:
        return doc_tu(word) or word
    except Exception:
        return word


def _respell_english(text: str) -> str:
    return _WORD.sub(_say_match, text)


def doc_viet(text: str, vietnamese: bool = False) -> str:
    """A Vietnamese sentence with English words mixed in -> what the Vietnamese voice should read.
    English words become their Vietnamese way of saying; punctuation, numbers and spacing are
    left exactly as they were.

    A sentence with no marked Vietnamese word (pure English) comes back untouched so the voice
    reads it as English. `vietnamese=True` means the caller already knows the whole message is
    Vietnamese (the browser decides per message), so an English-only piece is respelled too.
    """
    sentence = str(text or '')
    if vietnamese or co_tieng_viet(sentence):
        return _respell_english(sentence)
    return sentence


ENGLISH_VOICE = 'en-US-EmmaMultilingualNeural'
# One voice per language and gender. The owner's pick decides the gender; it is kept when it
# already speaks the language, otherwise the same-gender voice of that language reads.
VOICES_BY_GENDER = {
    'vi': {'f': 'vi-VN-HoaiMyNeural', 'm': 'vi-VN-NamMinhNeural'},
    'en': {'f': ENGLISH_VOICE, 'm': 'en-US-AndrewMultilingualNeural'},
}
_MALE_NAMES = (
    'namminh',
    'andrew',
    'brian',
    'william',
    'guy',
    'davis',
    'christopher',
    'eric',
    'roger',
    'steffan',
    'ryan',
    'thomas',
    'liam',
)
# Other languages (owner, 2026-11-15: Naota must talk in any language). A script that names its
# language gets that language's own voice; other Latin text gets the multilingual voice of the
# picked gender. Kana is checked before the CJK ideographs so Japanese is not read as Chinese.
_SCRIPT_VOICES = tuple(
    (re.compile(f'[{letters}]'), {'f': female, 'm': male})
    for letters, female, male in (
        (r'\u3040-\u30ff', 'ja-JP-NanamiNeural', 'ja-JP-KeitaNeural'),
        (r'\uac00-\ud7af', 'ko-KR-SunHiNeural', 'ko-KR-InJoonNeural'),
        (r'\u0e00-\u0e7f', 'th-TH-PremwadeeNeural', 'th-TH-NiwatNeural'),
        (r'\u4e00-\u9fff', 'zh-CN-XiaoxiaoNeural', 'zh-CN-YunxiNeural'),
        (r'\u0400-\u04ff', 'ru-RU-SvetlanaNeural', 'ru-RU-DmitryNeural'),
        (r'\u0600-\u06ff', 'ar-SA-ZariyahNeural', 'ar-SA-HamedNeural'),
        (r'\u0900-\u097f', 'hi-IN-SwaraNeural', 'hi-IN-MadhurNeural'),
        (r'\u0590-\u05ff', 'he-IL-HilaNeural', 'he-IL-AvriNeural'),
        (r'\u0370-\u03ff', 'el-GR-AthinaNeural', 'el-GR-NestorasNeural'),
    )
)
_EDGE_VOICE_NAME = re.compile(r'^[a-z]{2,3}-[A-Z]{2}-\w+Neural$')
# Letters only Vietnamese uses (co_tieng_viet accepts any non-ASCII word, kana included).
_ONLY_VIETNAMESE = re.compile(r'[ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệỉịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]', re.I)
# Marks Vietnamese shares with French and Spanish.
_SHARED_MARKS = re.compile(r'[àáâãèéêìíòóôõùúý]', re.I)
# Letters those languages have and Vietnamese lacks, or any script beyond Latin.
_NOT_VIETNAMESE = re.compile(r'[çœëïÿñßüöä¿¡]|[^\x00-\u024f\u1e00-\u1eff\u2000-\u206f]', re.I)


def _other_language_voice(text: str, voice: str) -> str:
    """The voice for text that is neither English nor Vietnamese.

    A multilingual voice (Emma, Andrew) stays, since it reads French, Spanish and Japanese; so does
    a voice the owner chose for that language ("fr-FR-DeniseNeural"). Only a voice unable to read
    the text is swapped: a Vietnamese or English-only voice reading Japanese came out as noise.
    """
    current = str(voice or '')
    if 'multilingual' in current.lower():
        return current
    gender = voice_gender(current)
    for script, voices in _SCRIPT_VOICES:
        if not script.search(text):
            continue
        wanted = voices[gender]
        same_locale = current.split('-')[:2] == wanted.split('-')[:2]
        return current if same_locale else wanted
    if current.lower().startswith(('vi-', 'en-')):
        return VOICES_BY_GENDER['en'][gender]  # multilingual, so any Latin-script language works
    return current


def _looks_vietnamese(text: str) -> bool:
    """Mirrors detect() in dashboard/voice-lang.js: a letter only Vietnamese has, or a mark it
    shares with French and Spanish while no letter of theirs that Vietnamese lacks appears."""
    sample = str(text or '')
    if _ONLY_VIETNAMESE.search(sample):
        return True
    return bool(_SHARED_MARKS.search(sample)) and not _NOT_VIETNAMESE.search(sample)


def voice_gender(voice: str) -> str:
    """ "m" or "f" for an Edge voice name. An unknown name counts as female, like the default Emma."""
    lowered = str(voice or '').lower()
    for name in _MALE_NAMES:
        if name in lowered:
            return 'm'
    return 'f'


def _vietnamese_voice(voice: str) -> bool:
    return str(voice or '').lower().startswith('vi-')


def speech_plan(text: str, voice: str, english=None) -> tuple:
    """(text to send to Edge, voice) for one chunk of an answer.

    English answers are read in English by a voice that speaks it; Vietnamese answers by a
    Vietnamese voice (Hoài My, Nam Minh) with English words said the Vietnamese way. The picked
    voice sets the gender. This replaced the older "whole answer in the ONE picked voice" rule,
    whose point was never to switch voice in the middle of a sentence; that still holds, as the
    voice is chosen once per message.

    `english` tells whether the WHOLE message is English (the browser decides it per message);
    None, from an older page or a voice note, means judge this text alone. A voice that is not an
    Edge voice name is never changed.
    """
    plain = str(text or '')
    hinted = english is not None
    if hinted:
        in_english, in_vietnamese = bool(english), not english
    else:
        in_english = is_english_text(plain)
        in_vietnamese = not in_english and _looks_vietnamese(plain)
    edge = bool(_EDGE_VOICE_NAME.match(str(voice or '')))
    if in_english:
        if edge and _vietnamese_voice(voice):
            voice = VOICES_BY_GENDER['en'][voice_gender(voice)]
        return plain, voice
    if not in_vietnamese:
        # French, Japanese and the like: the text as written, by a voice able to read it.
        if edge:
            voice = _other_language_voice(plain, voice)
        return plain, voice
    if edge and not _vietnamese_voice(voice):
        voice = VOICES_BY_GENDER['vi'][voice_gender(voice)]
    return doc_viet(plain, vietnamese=hinted), voice


def doc_cum(text: str) -> str:
    """Like doc_viet, without requiring any Vietnamese in the text. voice_brain uses it to
    compare how an English phrase SOUNDS when it checks a rewritten transcript."""
    return _respell_english(str(text or ''))
