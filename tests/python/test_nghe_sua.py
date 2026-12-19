"""Fixing misheard words from context (nghe_sua.sua) and the hotword hint for Whisper.

    python tests/run.py nghe_sua

Why this exists: owners mix Vietnamese and English, the recogniser misspells the assistant's name,
and the brain then answers the literal words. This layer fixes by SOUND and CONTEXT before the
sentence reaches the brain. NAOTA 1.0.0 changed the misheard forms to the new name ("Naôta",
"Nauta", "Nota", "Nau ta"). The lines that matter: a third person keeps their name ("nhắn cho
Nauta"), a two-word proper name stays ("Naôta Beckham"), ordinary Vietnamese with a close sound is
left alone ("nào ta", "lao ta"), and a sentence with nothing to fix comes back unchanged.
"""

import _paths  # noqa: E402,F401  (puts server/ on sys.path)

import nghe_sua  # noqa: E402

failed = []


def check(label, passed):
    print(f'{"ok   " if passed else "FAIL "}{label}')
    if not passed:
        failed.append(label)


NAME_ONLY = ['Naota']


def fix(text, vocabulary=NAME_ONLY):
    return nghe_sua.sua(text, vocabulary)


def unchanged(text, vocabulary=NAME_ONLY):
    return fix(text, vocabulary) == text


# Part 1: every spelling of "Naota" shares one sound key.
target_key = nghe_sua.khoa_am('Naota')
for spelling in ('Naota', 'NAOTA', 'naota', 'Naôta'):
    check(f'the sound key of {spelling!r} matches Naota', nghe_sua.khoa_am(spelling) == target_key)
check('Java does NOT share the Naota key', nghe_sua.khoa_am('Java') != target_key)

# Part 2: an exact sound match is fixed wherever it stands.
EXACT = [
    (
        'at the start: Naôta -> Naota',
        'Naôta mở trang việc giúp anh',
        'Naota mở trang việc giúp anh',
    ),
    (
        'hey Naôta',
        'hey Naôta, doanh thu hôm nay bao nhiêu',
        'hey Naota, doanh thu hôm nay bao nhiêu',
    ),
    ('at the end: cảm ơn Naôta', 'cảm ơn Naôta', 'cảm ơn Naota'),
    (
        'several spots in one sentence',
        'Naôta ơi, Naôta nghe rõ không',
        'Naota ơi, Naota nghe rõ không',
    ),
    (
        'line breaks and punctuation around the fix stay',
        'Ok Naôta.\nMở trang cài đặt!',
        'Ok Naota.\nMở trang cài đặt!',
    ),
]
for label, heard, meant in EXACT:
    check(label, fix(heard) == meant)

# Part 3: a looser match is ONLY fixed where the name is being called.
LOOSE = [
    ('Nauta ơi (calling the name) -> Naota', 'Nauta ơi, mấy giờ rồi', 'Naota ơi, mấy giờ rồi'),
    ('split in two: Nau ta at the start -> Naota', 'Nau ta, đọc tin mới', 'Naota, đọc tin mới'),
    ('cảm ơn Nota -> Naota', 'cảm ơn Nota', 'cảm ơn Naota'),
    (
        'Nauta at the start without calling the name stays',
        'Nauta mở trang việc giúp anh',
        'Nauta mở trang việc giúp anh',
    ),
]
for label, heard, meant in LOOSE:
    check(label, fix(heard) == meant)

# Part 4: no fixing at random.
LEAVE_ALONE = [
    'nhắn cho Naôta là tôi đến muộn',  # a third person
    'gặp Nauta lúc 3 giờ',
    'Naôta Beckham đá bóng hay',  # a two-word proper name
    'hôm nay nào ta cùng xem số liệu',  # "nào ta" is plain Vietnamese
    'Nào ta đi thôi',
    'lao ta về quê',
    'học Java với anh Nam',  # Java is not Naota
    'đọc file README.md và mở https://github.com/x',
    'doanh thu tháng này bao nhiêu',
    '',
]
for sentence in LEAVE_ALONE:
    check(f'left as is: {sentence[:40]!r}', unchanged(sentence))
check('nothing to fix gives back the SAME text', unchanged('xin chào'))
check('an already correct Naota is not touched', unchanged('Naota ơi mở lịch'))
twice = 'Naôta ơi Nau ta nghe không'
check('running it twice gives the same result (idempotent)', fix(fix(twice)) == fix(twice))
check('an empty vocabulary gives the text back', nghe_sua.sua('Naôta ơi', []) == 'Naôta ơi')

# Part 5: words the owner declared, several of them, including two-syllable ones.
DECLARED = ['Naota', 'OpenRouter', 'Pancake']
check(
    'Open Router (split) -> OpenRouter',
    fix('đổi bộ não sang open router đi', DECLARED) == 'đổi bộ não sang OpenRouter đi',
)
check('Pan cake -> Pancake', fix('xem đơn trên pan cake', DECLARED) == 'xem đơn trên Pancake')
check('Bánh kếp does not turn into Pancake', unchanged('ăn bánh kếp', DECLARED))

# Part 6: the vocabulary taken from settings, and the hint for Whisper.
settings = {'voice': {'hotwords': 'OpenRouter, Pancake\n naota ; Zalo,, Pancake'}}
words = nghe_sua.vocabulary(settings)
check(
    "Naota always comes first and only once, even when the owner typed 'naota'",
    words[0] == 'Naota'
    and words.count('Naota') == 1
    and all(w.lower() != 'naota' for w in words[1:]),
)
check(
    'split on commas, semicolons and new lines; duplicates dropped',
    words == ['Naota', 'OpenRouter', 'Pancake', 'Zalo'],
)
check('with no settings Naota is still there', nghe_sua.vocabulary({}) == ['Naota'])
check(
    'the Whisper hint is a comma list ending in a full stop',
    nghe_sua.goi_y_whisper(words, ky_thuat=()) == 'Naota, OpenRouter, Pancake, Zalo.',
)
check('the hint is empty when there are no words', nghe_sua.goi_y_whisper([], ky_thuat=()) == '')

# Part 7: priming with English words people mix in ("GitHub Actions" heard as "huyết áp Action").
hint = nghe_sua.goi_y_whisper(words)
check(
    'by default common English words are primed too',
    all(w in hint for w in ('GitHub Actions', 'deploy')),
)
check(
    "the owner's words come LAST (Whisper only keeps the end of the prompt)",
    hint.endswith('Naota, OpenRouter, Pancake, Zalo.'),
)
with_github = nghe_sua.goi_y_whisper(['Naota', 'github'])
pieces = [piece.strip(' .').lower() for piece in with_github.split(',')]
check(
    'a word the owner declared is not doubled (case does not matter)',
    pieces.count('github') == 1 and with_github.endswith('Naota, github.'),
)
long_words = [
    f'Tu{n:02d} dai dai dai dai' for n in range(20)
]  # about 460 characters, room for a few primers
crowded = nghe_sua.goi_y_whisper(long_words)
check(
    "over the limit the shared primers are trimmed and the owner's words kept",
    crowded.endswith(', '.join(long_words) + '.')
    and len(crowded) <= nghe_sua.MAX_GOI_Y
    and crowded.startswith('GitHub')
    and 'email' not in crowded,
)
check('a hint that fits stays within MAX_GOI_Y', len(hint) <= nghe_sua.MAX_GOI_Y)
check(
    'the shared primers do NOT enter the fuzzy fixing layer',
    'GitHub' not in nghe_sua.vocabulary(settings),
)

if failed:
    print('\nFAIL:', len(failed), failed)
    raise SystemExit(1)
print('\nOK - nghe_sua')
