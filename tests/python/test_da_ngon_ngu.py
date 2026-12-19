"""Multiple languages: detecting the language, pinning the reply language, and keeping every gate
language-aware.

    python tests/run.py da_ngon_ngu

The real defect measured on the code before this layer existed:

    "tóm tắt đơn hàng"    -> correctly blocked, takes the full path, Naota calls a tool for real
                             numbers
    "summarize my orders" -> SLIPPED through the token-saving shortcut. The shortcut deliberately
                             exposes no tools, so the model had no way to know the order count and
                             did the worst possible thing: made up a plausible number.

One question, two languages, two outcomes. The cause: the gate's DENY pattern knew `don hang` but
not `orders`. English was half served, and **half a vocabulary is more dangerous than none**:
Thai matched nothing and fell back to the safe full path, while English matched ALLOW and leaked.

This file pins both directions: Vietnamese keeps exactly its old behaviour, and English is blocked
just as firmly.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sys

import lang as lang_mod
import lang_registry
import lexicon
from fast_path_runtime import FastIntentClassifier
import readonly_path_runtime
import readonly_orchestrator
import chatbot_runtime
import chatbot_store

failures = []


def check(label, passed):
    print(f'       {"ok  " if passed else "FAIL"} {label}')
    if not passed:
        failures.append(label)


def detected(text):
    return lang_mod.detect(text)[0]


def resolve(text, **pins):
    return lang_mod.resolve(turn_text=text, **pins)


# Part 1: detection.
check(
    'Vietnamese diacritics are a sure signal', detected('tóm tắt đơn hàng hôm nay giúp anh') == 'vi'
)
check(
    'Vietnamese typed WITHOUT diacritics is still detected (very common)',
    detected('toi muon xem doanh thu thang nay the nao') == 'vi',
)
check(
    'English is detected through function words',
    detected('summarize my orders for this quarter please') == 'en',
)

# A trap that bit once: this Japanese sentence starts with KANJI, which sits in the Han range.
# Scanning character by character and returning at the first hit labelled it "zh".
check(
    'Japanese starting with kanji is ja, not zh',
    detected('今日の売上をまとめてください') == 'ja',
)
check('Thai is th', detected('สรุปยอดขายวันนี้ให้หน่อยครับ') == 'th')
check('a sentence too short is NOT guessed', detected('ok') == '')

# Part 2: pinning. Who pins the reply language, and what happens when nobody does.
# `resolve` no longer decides a reply language on its own when nothing is pinned. It returns
# `theo_nguoi_dung=True` and the prompt tells the model to follow the language the user just used.
#
# Why that was dropped: the old self-detecting version measured worse than the model. It got
# English right 16 of 18 times, and anyone writing Thai, Japanese, French or Spanish was ALWAYS
# answered in Vietnamese because those languages were not in the registry. The model follows every
# language correctly, at no cost.
decision = resolve('trả lời bằng tiếng Anh từ giờ nhé')
check(
    'an explicit order in the turn beats everything',
    decision.lang == 'en' and decision.source == 'turn' and not decision.theo_nguoi_dung,
)

decision = resolve('dịch bài này sang tiếng Anh giúp anh')
check("'translate this into English' is NOT a language switch", decision.source != 'turn')
# A complaint about the language is not an order to use it. "Why did you answer in English?" used
# to pin English for that turn, which meant answering the complaint in the very language
# complained about.
COMPLAINTS = (
    'sao em lại trả lời bằng tiếng Anh vậy?',
    'tại sao em nói tiếng Anh',
    'vì sao lại trả lời bằng tiếng Anh',
    'why did you reply in English?',
    'sao em trả lời bằng tiếng Anh',
)
for complaint in COMPLAINTS:
    decision = resolve(complaint)
    check(
        f"complaint '{complaint}' does NOT pin that language",
        not (decision.source == 'turn' and decision.lang == 'en'),
    )
decision = resolve('Ý là em trả lời anh bằng tiếng Việt chứ sao em lại trả lời bằng tiếng Anh vậy?')
check(
    'complaint about English plus an order for Vietnamese -> Vietnamese is pinned',
    decision.lang == 'vi' and decision.source == 'turn',
)
decision = resolve('em trả lời bằng tiếng Anh được không')
check(
    'a polite request phrased as a question is still an order',
    decision.lang == 'en' and decision.source == 'turn',
)

bot_beats_owner = resolve('anh muốn xem doanh thu tháng này', chatbot_pin='en', reply_pref='vi')
check("a chatbot pin beats the owner's setting", bot_beats_owner.lang == 'en')

# Nothing pinned -> let the model follow. Nearly every chat turn takes this path.
UNPINNED_TURNS = (
    'anh muốn xem doanh thu tháng này thế nào',
    'please show me the cost breakdown in detail',
    'สรุปยอดขายวันนี้ให้หน่อยครับ',
    '今日の売上はいくらですか',
    'les ventes du mois de juin sont bonnes',
)
for turn in UNPINNED_TURNS:
    check(f'no pin -> the model follows: {turn[:32]}', resolve(turn).theo_nguoi_dung)

# A pin must NAME the language and switch following OFF, or the pin means nothing.
PINS = (
    ({'reply_pref': 'en'}, 'en'),
    ({'chatbot_pin': 'vi'}, 'vi'),
    ({'brain_pin': 'en'}, 'en'),
    ({'channel_default': 'vi'}, 'vi'),
)
for pin, expected in PINS:
    decision = resolve('anh muốn xem doanh thu', **pin)
    check(
        f'pin {list(pin)[0]} -> names {expected}, does not follow',
        decision.lang == expected and not decision.theo_nguoi_dung,
    )

# Background work has no user turn to follow, so a language must be named.
decision = resolve('', ui_lang='en')
check(
    'background work (no user text) names a language instead of following',
    decision.lang == 'en' and not decision.theo_nguoi_dung,
)
decision = resolve('')
check(
    'background work with nothing configured uses the default',
    decision.lang == lang_registry.MAC_DINH and not decision.theo_nguoi_dung,
)

# The prompt block must say exactly one of the two things, never both.
follow_block = lang_mod.khoi_ngon_ngu(resolve('show me the revenue by channel'))
pinned_block = lang_mod.khoi_ngon_ngu(resolve('cho anh xem', reply_pref='en'))
# 2026-11-15: the block is in English (the kernel already was), see lang.khoi_ngon_ngu.
FOLLOW_PHRASE = "language of the user's latest message"
check(
    'the FOLLOW block tells the model to follow the user and names no language',
    FOLLOW_PHRASE in follow_block and 'Reply language:' not in follow_block,
)
check(
    'the PIN block names the exact language',
    'Reply language: English (en), set in Settings.' in pinned_block
    and FOLLOW_PHRASE not in pinned_block,
)
check(
    'the FOLLOW block still says to keep proper nouns, paths and code as they are',
    'Do not translate' in follow_block,
)

# Part 3: the shortcut gate. Vietnamese unchanged, English held to the same bar.
gate = FastIntentClassifier()


def shortcut_ok(text, **kwargs):
    return gate.classify(text, **kwargs).eligible


# Vietnamese must behave exactly as before the regexes moved into the lexicon.
VI_BLOCKED = (
    'Đính kèm file này giúp anh',
    'Doanh thu hôm nay bao nhiêu',
    'Gửi email cho khách giúp anh',
    'Đặt lịch họp ngày mai',
)
for sentence in VI_BLOCKED:
    check(f'VI still blocked: {sentence[:34]}', not shortcut_ok(sentence))
check('VI self-contained still takes the shortcut', shortcut_ok('Giải thích entropy là gì'))
check('VI writing task still takes the shortcut', shortcut_ok('Viết cho anh 5 tiêu đề về học tập'))

# The very defect this file exists to stop.
SAME_QUESTION_TWO_LANGUAGES = (
    ('tóm tắt đơn hàng', 'summarize my orders'),
    ('doanh thu tháng này bao nhiêu', 'how much did we make this month'),
    ('nhắc tôi 7h sáng mai', 'remind me tomorrow at 7am'),
    ('sửa file ghi chú giúp anh', 'edit my notes file'),
    ('kiểm tra hộp thư giúp anh', 'check my inbox'),
)
for vietnamese, english in SAME_QUESTION_TWO_LANGUAGES:
    vi_ok = shortcut_ok(vietnamese)
    en_ok = shortcut_ok(english)
    check(f'VI and EN end the same way: {english[:30]}', vi_ok == en_ok and en_ok is False)

check('EN self-contained still takes the shortcut', shortcut_ok('explain what entropy is'))
check(
    'EN arithmetic still takes the shortcut when the language is known',
    shortcut_ok('calculate 15 percent of 2400', lang='en'),
)
# With no language detected the gate REFUSES, even when a word looks perfectly self-contained.
# Taking the shortcut would mean claiming to understand a sentence whose language was never read;
# refusing costs only tokens, and that is a price worth paying.
check(
    'unknown language: no shortcut, even with a word that ALLOW accepts',
    not shortcut_ok('translate zbcd qwerty mnop vlkx'),
)

# Accented Vietnamese and accented European languages must be told apart: a single "de" in a
# French sentence once got the whole thing scored as Vietnamese, and Naota answered a French
# speaker in Vietnamese.
check(
    'French is NOT taken for Vietnamese',
    detected('Peux-tu me résumer les ventes du mois de juin ?') != 'vi',
)
check('Spanish neither', detected('¿Cuánto vendimos este mes en la tienda?') != 'vi')
check('but short unaccented Vietnamese is still detected', detected('entropy la gi') == 'vi')

# `lang_cau_hoi` only takes what was detected in THIS turn. The old version borrowed the session's
# language when a sentence was too short; that went away with the session layer, rightly so:
# borrowing is guessing, and a gate that guesses wrong scores the text with the wrong vocabulary.
arithmetic = resolve('calculate 15 percent of 2400')
check(
    'a language detected in the turn is used by the gate right away',
    arithmetic.lang_cau_hoi == 'en'
    and shortcut_ok('calculate 15 percent of 2400', lang=arithmetic.lang_cau_hoi),
)
check(
    'a sentence too short gives the gate no language, which must degrade safely',
    resolve('cho anh xem').lang_cau_hoi == '',
)
# A PINNED language never leaks into the gate: it says what Naota answers in, not what the user
# is writing.
check(
    'a pinned language does NOT leak into the gate',
    resolve('cho anh xem', reply_pref='en').lang_cau_hoi == '',
)
check(
    "and a pin does not hide the question's REAL language",
    resolve('anh muốn xem doanh thu tháng này', reply_pref='en').lang_cau_hoi == 'vi',
)

# Part 4: the fallback rule. A missing vocabulary makes Naota COST more, never makes it LOOSER.
thai = gate.classify('สรุปยอดขายวันนี้ให้หน่อยครับ')
check('a language without a lexicon may NOT take the shortcut', not thai.eligible)
check(
    "and the reason says the lexicon is missing, not a lucky 'uncertain'",
    'no_lexicon' in thai.reason,
)

japanese = gate.classify('今日の売上をまとめてください')
check('Japanese too', not japanese.eligible and 'no_lexicon' in japanese.reason)

check(
    'a missing lexicon makes get() return None instead of quietly using Vietnamese',
    lexicon.get('th') is None,
)
check(
    'every lexicon declares ALL required sets',
    all(
        all(hasattr(lexicon.get(code), name) for name in lexicon.BAT_BUOC)
        for code in lexicon.ma_list()
    ),
)

# Part 5: the two read-only gates.
WRITE_REQUESTS = {
    'Vietnamese': ('Đặt lịch họp ngày mai', 'Đăng bài lên trang'),
    'English': ('Schedule a meeting for tomorrow', 'Post this to the page'),
}
for module, gate_name in (
    (readonly_path_runtime, 'readonly_path'),
    (readonly_orchestrator, 'orchestrator'),
):
    for language, sentences in WRITE_REQUESTS.items():
        for sentence in sentences:
            check(
                f'{gate_name} blocks a {language} write intent: {sentence[:26]}',
                module._cong_chi_doc(module._norm(sentence), sentence) == 'write_intent',
            )

# Part 6: dedicated chatbots. A bot's language is INDEPENDENT of the owner's.
check('a bot defaults to auto', chatbot_store._clean_ngon_ngu(None) == 'auto')
check(
    'an unknown code falls back to auto instead of being stored',
    chatbot_store._clean_ngon_ngu('xx') == 'auto',
)
check('a valid code is kept', chatbot_store._clean_ngon_ngu('EN_us') == 'en')

auto_bot_prompt = chatbot_runtime.build_bot_prompt({'name': 'Trợ lý', 'ngon_ngu': 'auto'})
english_bot_prompt = chatbot_runtime.build_bot_prompt({'name': 'Trợ lý', 'ngon_ngu': 'en'})
FOLLOW_CUSTOMER = 'ngôn ngữ khách đang nhắn'
check("an auto bot is told to follow the customer's language", FOLLOW_CUSTOMER in auto_bot_prompt)
# 2026-11-15 (owner): bots no longer pin a language; a value left on an older bot record is ignored.
check(
    "a bot with an old ngon_ngu still follows the customer's language",
    FOLLOW_CUSTOMER in english_bot_prompt and 'Answer in English.' not in english_bot_prompt,
)
check(
    'a bot prompt ALWAYS has a language line, even with nothing declared',
    'NGÔN NGỮ' in chatbot_runtime.build_bot_prompt({'name': 'Trợ lý'}),
)

# Part 7: the registry.
check('a full locale code is normalised', lang_registry.chuan_hoa('vi-VN') == 'vi')
check('an unknown code is empty, not silently the default', lang_registry.chuan_hoa('xx') == '')
check('get() never raises', lang_registry.get('xx').code == 'vi')
check(
    'ElevenLabs is empty on purpose (its voices are multilingual)',
    lang_registry.giong_tts('en', 'elevenlabs') == '',
)
check(
    'Edge has its own voice per language',
    lang_registry.giong_tts('vi', 'edge') != lang_registry.giong_tts('en', 'edge'),
)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + '; '.join(failures[:5]))
    sys.exit(1)
print('Tất cả xanh.')
