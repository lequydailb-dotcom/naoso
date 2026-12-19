"""Respelling English words as Vietnamese syllables (phien_am), plus the two places using it.

    python tests/run.py phien_am

Why it exists: English words are read the way a Vietnamese speaker says them, with the whole
sentence in ONE chosen voice ("Micro" becomes "mi cờ rô", "Emma" becomes "em ma", "GitHub
Action" becomes "ghít hắp ác sừn"). The earlier approach stitched two voices together, which
swung between English and Vietnamese and still came out as Hoài My whatever was picked. The
same respelling lets the transcript-rewrite guard compare sounds: speech-to-text heard
"GitHub Actions" as "huyết áp Action", which a spelling comparison blocks but a sound
comparison accepts. Offline: edge_tts is replaced by a stub module.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import sys
import tempfile
import types

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-phien-am-'))

import phien_am as P  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


HOAI_MY = 'vi-VN-HoaiMyNeural'
NAM_MINH = 'vi-VN-NamMinhNeural'
EMMA = 'en-US-EmmaMultilingualNeural'
ANDREW = 'en-US-AndrewMultilingualNeural'
GITHUB_VI = 'Mở GitHub Actions nhé'
GITHUB_SPOKEN = 'Mở ghít hắp ác sừn nhé'

# ---- 1. the examples written in the convention -------------------------------------------
check('Micro reads mi cờ rô', P.doc_tu('Micro') == 'mi cờ rô')
check('Emma reads em ma', P.doc_tu('Emma') == 'em ma')
check('GitHub Actions reads ghít hắp ác sừn', P.doc_viet('Mở GitHub Actions nhé') == GITHUB_SPOKEN)

# ---- 2. CMU dictionary lookup and the syllable rules ---------------------------------------
check(
    'the CMU dictionary loads (data_phien_am/cmudict.txt.gz)',
    P.tra_cmu('action') == ['AE1', 'K', 'SH', 'AH0', 'N'],
)
check('a word missing from CMU gives None', P.tra_cmu('zzqxv') is None)
SPOKEN_WORDS = {
    'deploy': 'đi pờ lôi',
    'check': 'chéc',
    'pass': 'pát',
    'quick': 'quých',
    'street': 'sờ trít',
    'network': 'nét uớc',
    'python': 'pai thon',
    'computer': 'cừm piu tờ',
    'customer': 'cắt tờ mờ',
    'discount': 'đít cao',
}
for word, spoken in SPOKEN_WORDS.items():
    check(f'{word} reads {spoken}', P.doc_tu(word) == spoken)
check(
    'acronyms are spelled letter by letter the Vietnamese way',
    P.doc_tu('VPS') == 'vi pi ét' and P.doc_tu('MCP') == 'em xi pi',
)
check('a camel-case compound is split before reading', P.doc_tu('NodeRunner').count(' ') >= 2)
check('an unknown word still yields text, never empty or an error', bool(P.doc_tu('Zxqtrom')))
check(
    'stop syllables take the acute tone, inserted ones the grave tone',
    'ác' in P.doc_tu('action') and 'cờ' in P.doc_tu('micro'),
)

# ---- 3. doc_viet changes the English words and nothing else ---------------------------------
MIXED = 'Em đã chạy lại workflow trên GitHub Actions, build pass rồi, anh có thể deploy lên VPS.'
mixed_spoken = P.doc_viet(MIXED)
ENGLISH_IN_MIXED = ('workflow', 'GitHub', 'Actions', 'build', 'pass', 'deploy', 'VPS')
check(
    'mixed sentence: every English word got replaced',
    all(word not in mixed_spoken for word in ENGLISH_IN_MIXED),
)
check(
    'mixed sentence: Vietnamese parts and punctuation are untouched',
    mixed_spoken.startswith('Em đã chạy lại ')
    and ', anh có thể ' in mixed_spoken
    and mixed_spoken.endswith('.')
    and 'rồi,' in mixed_spoken,
)


def unchanged(text):
    return P.doc_viet(text) == text


check(
    'an all-English sentence is left as is (so it is voiced as English)',
    unchanged('The build passed on GitHub Actions.'),
)
PLAIN_VI = 'Anh cứ nói to lên, em in hoá đơn rồi so sánh nhé, ai cũng được.'
check('unaccented Vietnamese words (to, in, so, ai) are not respelled', unchanged(PLAIN_VI))
check(
    'numbers, paths and spacing stay as they were',
    unchanged('Giá 12.500 đồng,  xem ở trang chủ nhé'),
)
check('empty input gives empty output', P.doc_viet('') == '' and P.doc_viet(None) == '')

# ---- 3b. an English answer is voiced in English ----------------------------------------------
# Owner: an English answer is read in English, not half and half; Vinglish is fine when the
# user speaks Vietnamese. The decision is taken over the whole message.
EN_ANSWER = 'Open the Hội thoại page to see your chats.'
check(
    'an English answer that names a Vietnamese page counts as English', P.is_english_text(EN_ANSWER)
)
check(
    'a longer English answer counts as English',
    P.is_english_text("Sure, here is the summary of today's sales. Revenue went up ten percent."),
)
VIETNAMESE_SAMPLES = (
    'Bật Dark Mode trong Settings nhé anh.',
    MIXED,
    'Naota hỗ trợ Claude Code, ChatGPT, OpenRouter.',
    'Câu "The quick brown fox jumps over the lazy dog" nghĩa là gì?',
    'Anh cứ nói to lên, em in hoá đơn rồi so sánh nhé, do đó ai cũng được.',
)
for sample in VIETNAMESE_SAMPLES:
    check(f'Vietnamese is still Vietnamese: {sample[:30]!r}', not P.is_english_text(sample))


def plan(text, voice, *english_hint):
    return P.speech_plan(text, voice, *english_hint)


check(
    'English answer: same text, Emma replaces Hoai My',
    plan(EN_ANSWER, HOAI_MY, True) == (EN_ANSWER, P.ENGLISH_VOICE),
)
check(
    'English answer: an owner-picked multilingual voice is respected',
    plan(EN_ANSWER, ANDREW, True) == (EN_ANSWER, ANDREW),
)
check(
    'English answer with no language hint (older page) still goes English',
    plan(EN_ANSWER, HOAI_MY) == (EN_ANSWER, P.ENGLISH_VOICE),
)
check(
    'Vietnamese answer keeps Vinglish and uses Hoai My when Emma (female) is picked',
    plan(GITHUB_VI, EMMA, False) == (GITHUB_SPOKEN, HOAI_MY),
)
check(
    'Vietnamese answer with a male English voice picked uses Nam Minh',
    plan(GITHUB_VI, ANDREW, False)[1] == NAM_MINH,
)
check(
    'English answer with Nam Minh picked uses a male English voice',
    plan(EN_ANSWER, NAM_MINH, True)[1] == ANDREW,
)
check(
    'no hint: a Vietnamese chunk is given the Vietnamese voice',
    plan('Chào anh, em là Naota nhé.', EMMA)[1] == HOAI_MY,
)
FRENCH = 'Ça va très bien, merci.'
JAPANESE = '今日は晴れです。'
check(
    'no hint: French and Japanese keep their text and voice',
    plan(FRENCH, EMMA) == (FRENCH, EMMA) and plan(JAPANESE, EMMA) == (JAPANESE, EMMA),
)
check(
    'a voice that is not an Edge name is never replaced',
    plan('Mở GitHub nhé', 'alloy', False)[1] == 'alloy',
)
check(
    'Vietnamese answer: an English-only piece is respelled as well',
    'quick' not in plan('The quick brown fox.', EMMA, False)[0],
)

catalog_js = (ROOT / 'dashboard' / 'voice-catalog.js').read_text(encoding='utf-8')
catalog_gender = {
    name.lower(): gender
    for name, gender in re.findall(r'["\']?([A-Za-z-]+)["\']?:\s*["\']([fmn])["\']', catalog_js)
}
index_html = (ROOT / 'dashboard' / 'index.html').read_text(encoding='utf-8')
voice_select = re.search(r'<select id="voiceSel".*?</select>', index_html, re.S).group(0)
offered_edge = re.findall(r'value="([^"]+Neural)"', voice_select)
mismatched = []
for voice in offered_edge:
    expected = catalog_gender.get(voice.lower())
    if expected in ('f', 'm') and P.voice_gender(voice) != catalog_gender[voice.lower()]:
        mismatched.append(voice)
check(
    f'server voice genders agree with voice-catalog.js for every Edge voice offered {mismatched}',
    bool(offered_edge) and not mismatched,
)
import voice_note  # noqa: E402

check(
    'voice note: an English note naming a Vietnamese page does not get Hoai My',
    not voice_note.pick_voice(EN_ANSWER, '', HOAI_MY).startswith('vi-'),
)
check(
    'voice note: a Vietnamese note stays with Hoai My',
    voice_note.pick_voice(MIXED, '', HOAI_MY) == HOAI_MY,
)
check(
    'no hint, plain English chunk: same as before',
    plan('The build passed.', EMMA) == ('The build passed.', EMMA),
)

# ---- 4. the transcript-rewrite guard compares by sound ----------------------------------------
import voice_brain as vb  # noqa: E402

ACCEPTED_FIXES = (
    ('vẫn không nhận ra huyết áp Action luôn', 'vẫn không nhận ra GitHub Actions luôn'),
    ('anh hỏi về khít half action', 'anh hỏi về GitHub Actions'),
    ('Cho anh hỏi về phía SH Action thì', 'Cho anh hỏi về GitHub Actions thì'),
    ('mở trang mên', 'mở trang main'),
    ('xin chào Naôta', 'xin chào Naota'),
)
for heard, corrected in ACCEPTED_FIXES:
    check(
        f'a sound-alike fix is taken: {heard!r}',
        vb.safe_transcript_rewrite(heard, corrected) == corrected,
    )
MEANING_CHANGES = (
    ('trả lời khách đi', 'trở thành khách đi'),
    ('gửi email cho sếp', 'gửi Zalo cho sếp'),
    ('không gửi nữa', 'có gửi nữa'),
    ('xoá file báo cáo', 'sửa file báo cáo'),
    ('chuyển năm triệu', 'chuyển nam triệu'),
    ('vâng em hiểu', 'Vân em hiểu'),
    ('bán cho anh', 'ban cho anh'),
    ('nhắn cho khách là mai giao', 'nhắn cho khách là mai giao hàng'),
)
for heard, corrected in MEANING_CHANGES:
    check(
        f'a fix that changes meaning is blocked: {heard!r} -> {corrected!r}',
        vb.safe_transcript_rewrite(heard, corrected) == heard,
    )


# ---- 5. /tts hands Edge the respelled text, in the right voice, in one call ------------------
class StubCommunicate:
    calls = []

    def __init__(self, text, voice, rate='+0%', **options):
        StubCommunicate.calls.append((text, voice))

    async def stream(self):
        yield {'type': 'audio', 'data': b'ID3abc'}


stub_edge = types.ModuleType('edge_tts')
stub_edge.Communicate = StubCommunicate
sys.modules['edge_tts'] = stub_edge

import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app, base_url='http://127.0.0.1')


def speak(**params):
    StubCommunicate.calls = []
    return client.get('/tts', params=params)


real_read_settings = main.cfgmod.read_settings
main.cfgmod.read_settings = lambda: {'voice': {'tts_provider': 'edge'}, 'model': {}}
try:
    for picked in (HOAI_MY, ANDREW):
        response = speak(text=GITHUB_VI, voice=picked)
        voices_used = [voice for _text, voice in StubCommunicate.calls]
        # Vietnamese text is read by a Vietnamese voice of the same gender as the pick.
        check(
            f'/tts {picked}: 200 và gọi Edge MỘT lần, giọng Việt cùng giới',
            response.status_code == 200
            and voices_used == [P.speech_plan('Mở', picked, False)[1]]
            and StubCommunicate.calls[0][1].startswith('vi-'),
        )
        check(
            f'/tts {picked}: Edge nhận câu đã phiên âm',
            StubCommunicate.calls and StubCommunicate.calls[0][0] == GITHUB_SPOKEN,
        )
    speak(text='The build passed.', voice=EMMA)
    check(
        '/tts câu thuần tiếng Anh: giữ nguyên chữ',
        StubCommunicate.calls[0][0] == 'The build passed.',
    )
    speak(text=EN_ANSWER, voice=HOAI_MY, en='1')
    check(
        '/tts English answer: text kept, Emma reads it instead of Hoai My',
        StubCommunicate.calls == [(EN_ANSWER, P.ENGLISH_VOICE)],
    )
finally:
    main.cfgmod.read_settings = real_read_settings

check(
    'main.py no longer has the two-voice stitching path',
    'tts_tron_tieng' not in (SERVER / 'main.py').read_text(encoding='utf-8'),
)
cmu_license = SERVER / 'data_phien_am' / 'LICENSE-cmudict'
check(
    'the CMU data licence ships next to the data file',
    cmu_license.is_file() and 'Carnegie Mellon' in cmu_license.read_text(encoding='utf-8'),
)

if failures:
    print('\nFAIL:', len(failures), failures)
    raise SystemExit(1)
print('\nOK - phien_am')
