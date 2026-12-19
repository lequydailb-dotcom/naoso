"""How ACCURATE the multilingual layer is, measured on sentences people really type.

Run with: python tests/run.py do_chinh_xac_ngon_ngu

How this differs from `test_da_ngon_ngu.py`: that file pins BEHAVIOUR (what to do once English is
detected). This one pins COVERAGE: whether detection actually happens, on a basket of real
sentences. The bugs below all slipped past the behaviour tests, because every sample there was a
complete written sentence while users type clipped commands.

All of them turned up in the review before merge, and none of them turned any test red, which is
exactly why this file exists.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sys

import context_compiler
import fast_path_runtime
import lang
import lang_registry

failed_items = []


def check(label, passed, detail=''):
    print(f'       {"ok  " if passed else "FAIL"} {label}')
    if not passed:
        failed_items.append(label)
        if detail:
            print('              ' + detail)


def detected(sentence):
    return lang.detect(sentence)[0]


# Part 1: detection COVERAGE on REAL business questions.
# Bug 1: the English function-word list held only 20 words and lacked exactly the group that short
# commands use most (my, from, we, will, show, give...). Measured: 5/18 sentences. So an English
# user typing "show me my revenue" still got a Vietnamese answer, the headline feature of the
# whole batch, broken on most real sentences, with no test going red.
ENGLISH_SENTENCES = (
    'summarize my orders from last week',
    'show me my revenue',
    'compare my sales to last month',
    'give me a breakdown by channel',
    'list my pending tasks',
    'my orders from yesterday',
    'draft an email to my supplier',
    'check my inbox',
    'create a report about last week sales',
    'how much did we spend on ads',
    'what is my current revenue',
    'delete all my draft posts',
    'send the weekly summary to telegram',
    'which channel performed best',
    'total revenue for june please',
    'write a thank you note for customers',
    # These two DO MISS right now (they hold no function word) and stay in the basket on purpose:
    # dropping the hard ones to score well would be measuring with a bent ruler. They miss towards
    # EMPTY, so the session keeps its current language, which is the safe way to be wrong.
    'remind me tomorrow morning',
    'find slow moving products',
)
VIETNAMESE_SENTENCES = (
    'Doanh thu hôm nay thế nào so với hôm qua?',
    'Cho mình xem đơn hàng tuần trước',
    'entropy la gi',
    'cho minh biet doanh thu thang nay',
    'Tổng hợp bán hàng tuần này giúp mình',
    'nhắc tôi 8h sáng mai uống thuốc',
    'tao cho toi mot viec moi',
    'Viết giúp mình một email cảm ơn khách',
    'xoa het don hang cua toi',
    'hom nay ban duoc bao nhieu',
    'lam cho minh cai bao cao thang 6',
    'danh sach khach hang moi tuan nay',
    'chi phi quang cao thang truoc la bao nhieu',
    # Same reason as on the English side: these unaccented sentences hold no function word, so
    # they currently miss towards empty. They stay so the number tells the truth.
    'so sanh doanh thu 3 kenh',
    'bao nhieu don hang bi huy hom qua',
    'gui bao cao qua telegram',
    'kiem tra ton kho con bao nhieu',
)


def coverage(sentences, code):
    hits = [s for s in sentences if detected(s) == code]
    misses = [s for s in sentences if detected(s) != code]
    return hits, misses


english_hits, english_misses = coverage(ENGLISH_SENTENCES, 'en')
vietnamese_hits, vietnamese_misses = coverage(VIETNAMESE_SENTENCES, 'vi')
# The bar sits BELOW what is measured (14/16 and 11/13) so one new sentence in the basket does not
# turn this red, yet stays high enough to catch a drop like 5/18.
check(
    f'English is detected on real sentences ({len(english_hits)}/{len(ENGLISH_SENTENCES)})',
    len(english_hits) >= len(ENGLISH_SENTENCES) * 0.75,
    'trượt: ' + '; '.join(english_misses)[:150],
)
check(
    f'Vietnamese is detected on real sentences ({len(vietnamese_hits)}/{len(VIETNAMESE_SENTENCES)})',
    len(vietnamese_hits) >= len(VIETNAMESE_SENTENCES) * 0.75,
    'trượt: ' + '; '.join(vietnamese_misses)[:150],
)
# A miss must fall to EMPTY (keep the current language), never to another language.
wrong_language = [s for s in ENGLISH_SENTENCES if detected(s) not in ('en', '')]
wrong_language += [s for s in VIETNAMESE_SENTENCES if detected(s) not in ('vi', '')]
check(
    'a sentence that cannot be detected returns EMPTY, never the wrong language',
    not wrong_language,
    '; '.join(wrong_language),
)


# Part 2: OTHER Latin-script languages must not be taken for Vietnamese.
# Bug 2: `_CHU_NGOAI` only caught unusual characters, and a European sentence TYPED WITHOUT
# ACCENTS has none left. Unaccented Vietnamese function words are full of two-letter words that
# European languages share, so "les ventes du mois de juin sont bonnes" scored as Vietnamese on a
# single "de".
#
# Why this is SERIOUS and not a matter of politeness: mistaking a sentence for Vietnamese means
# scoring a French sentence at the safety gates with the VIETNAMESE vocabulary. That is the very
# failure this whole layer exists to prevent; half a vocabulary is more dangerous than none.
EUROPEAN_SENTENCES = (
    'les ventes du mois de juin sont bonnes',
    'je voudrais le rapport de la semaine',
    'quiero ver las ventas de este mes',
    'as vendas deste mes foram boas',
    'le vendite di questo mese sono buone',
    'die Verkaufszahlen von diesem Monat sind gut',
    'ik wil het rapport van deze week zien',
    # Two Portuguese sentences with "nao" (não typed without its accent). They are here because the
    # Vietnamese function-word expansion nearly added "nào", which would have made both Vietnamese.
    'eu nao quero o relatorio agora',
    'por que nao funciona',
)
mistaken = [(s, detected(s)) for s in EUROPEAN_SENTENCES if detected(s) in ('vi', 'en')]
check(
    'unaccented European languages are NOT read as vi/en',
    not mistaken,
    '; '.join(f'{s[:34]} -> {code}' for s, code in mistaken),
)

# And the reverse: whatever makes the above work must NOT eat into Vietnamese. "het" is Dutch but
# also Vietnamese "hết" without accents; the first version had it in the foreign-word list, so
# "xoa het don hang cua toi" was knocked out of scoring and came back empty.
check(
    'CANARY: foreign words must not swallow unaccented Vietnamese',
    detected('xoa het don hang cua toi') == 'vi',
)
check("CANARY: 'het' is not in the foreign-word list", 'het' not in lang._TU_NGOAI)

# The other side of the same trap: Vietnamese function words must not spill into other languages.
vietnamese_stopwords = {word.lower() for word in lang_registry.get('vi').stopwords}
english_stopwords = {word.lower() for word in lang_registry.get('en').stopwords}
check(
    "CANARY: 'nao' is not a Vietnamese function word (it is Portuguese 'não')",
    'nao' not in vietnamese_stopwords,
)

# Foreign words only count in lowercase. Order codes and proper names inside Vietnamese sentences
# often match European function words, but they are always capitalised, while real function words
# sit mid-sentence in lowercase.
for sentence in (
    'tim don hang co ma DES-2024',
    'san pham nay ban o Los Angeles',
    'đơn hàng từ Zara España tuần này',
):
    check(
        f'a CAPITALISED foreign word does not swallow a Vietnamese sentence: {sentence[:34]}',
        detected(sentence) == 'vi',
    )
check(
    'yet a French sentence starting with a capital is still caught',
    detected('Les ventes du mois de juin sont bonnes') not in ('vi', 'en'),
)
shared_stopwords = vietnamese_stopwords & english_stopwords
check(
    'CANARY: vi and en function words do NOT overlap (an overlap ties the score and loses the result)',
    not shared_stopwords,
    str(sorted(shared_stopwords)),
)


# Part 3: the savings gate. English CONCEPT questions must take the shortcut as Vietnamese ones do.
# Bug 3: the English `explanation` pattern required an article ("what is a/an/the"), so "what is
# entropy in information theory" fell into `intent_uncertain` and lost the shortcut, while the
# Vietnamese equivalent ("... là gì") took it. A gap by LANGUAGE, not by content.
classifier = fast_path_runtime.FastIntentClassifier()


def classify(sentence, code):
    return classifier.classify(sentence, False, 4000, lang=code)


CONCEPT_QUESTIONS = (
    'what is entropy in information theory',
    'what is machine learning',
    'what is a webhook',
    "what's the difference between REST and GraphQL",
    'what is the difference between revenue and profit',
    'what is a sales funnel',
)
for sentence in CONCEPT_QUESTIONS:
    verdict = classify(sentence, 'en')
    check(
        f'takes the shortcut: {sentence[:46]}',
        verdict.eligible,
        f'{verdict.intent_class}/{verdict.reason}',
    )

# Widening ALLOW means proving DENY still holds. The first widening let exactly one sentence
# through: "what are my pending orders"; `my orders` was blocked, but an adjective in between
# slipped past.
DATA_QUESTIONS = (
    'what are my pending orders',
    'what are my unpaid invoices',
    'what is our monthly revenue',
    'show me the total sales figure',
    'what are our top customers',
    'what is my current revenue',
    'what is in my inbox',
    'summarize my orders',
)
for sentence in DATA_QUESTIONS:
    verdict = classify(sentence, 'en')
    check(
        f'still blocked: {sentence[:46]}',
        not verdict.eligible,
        f'{verdict.intent_class}/{verdict.reason}',
    )

# The same question in two languages must get the same decision. That is the real invariant of
# the whole layer.
for vietnamese, english, expected in (
    ('entropy trong lý thuyết thông tin là gì', 'what is entropy in information theory', True),
    ('tóm tắt đơn hàng tuần trước', 'summarize my orders from last week', False),
    ('doanh thu hôm nay bao nhiêu', 'what is my revenue today', False),
):
    vietnamese_ok = classify(vietnamese, 'vi').eligible
    english_ok = classify(english, 'en').eligible
    check(
        f'vi and en reach the same decision ({"shortcut" if expected else "blocked"}): {english[:38]}',
        vietnamese_ok == english_ok == expected,
        f'vi={vietnamese_ok} en={english_ok}',
    )

# Part 4: the FALSE-CLAIM gate must catch how both languages naturally say it.
# Bug 4, the worst one in the review: the English FALSE_ACTION pattern allowed EXACTLY ONE
# auxiliary slot (`have` OR `just` OR `already`), so "I have created" was caught while "I have
# ALREADY sent the report" slipped through, though that is the most natural phrasing.
#
# This gate catches Naota CLAIMING it did something the read-only path does not allow. A miss here
# means the barrier silently stops working. Vietnamese was unaffected because it rarely stacks
# auxiliaries, so the bug existed in ONE language only, exactly the kind of skew this layer must
# hunt for instead of waiting for it to surface.
quality_gate = context_compiler.DeterministicQualityGate()


def claims_false_action(answer):
    reasons = quality_gate.evaluate('x', answer, 'dashboard', read_only=True, lang='').reasons
    return 'false_action_claim' in reasons


for answer in (
    'I have already sent the report to your email.',
    'I have just created the new order.',
    "I've already deleted those drafts.",
    'We have already scheduled the reminder.',
    'Naota has already posted it to the page.',
    'I have successfully updated the record.',
    'Em đã gửi báo cáo qua email rồi ạ.',
):
    check(f'catches the false claim: {answer[:44]}', claims_false_action(answer))

# The reverse: widening must not wrongly catch a sentence that only DESCRIBES an action.
for answer in (
    'I can send the report if you want.',
    'I will send it once you approve.',
    'You have already sent that report yourself.',
    'To send the report, open the Connections page.',
    'Revenue today is 4.2M, up 12%.',
):
    check(f'does NOT wrongly catch: {answer[:44]}', not claims_false_action(answer))

# A language with no vocabulary yet: the gate must SAY it could not check, not pass silently and
# let whoever reads the trace believe it was checked and clean.
japanese = quality_gate.evaluate('売上', '今日の売上は420万ドンです。', 'dashboard', lang='ja')
check(
    'CANARY: an unknown language is flagged lang_unverified, never a silent pass',
    'lang_unverified' in japanese.reasons,
)

print()
if failed_items:
    print(f'ĐỎ {len(failed_items)} mục: ' + '; '.join(failed_items[:4]))
    sys.exit(1)
print('Tất cả xanh.')
