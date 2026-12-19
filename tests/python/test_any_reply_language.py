"""Naota answers in whatever language the person writes, not just Vietnamese or English.

Run offline with:  python tests/run.py any_reply_language

The owner's rule (15/11/2026): the language setting only changes the interface; the model itself
follows the language of whoever is talking, the way Claude or ChatGPT do. What this file pins down:

1. background work (Kanban tasks, reminders, loops, learning) no longer builds a prompt that names
   Vietnamese, so an English or Japanese owner gets background reports in their own language;
2. the reply-language pickers in Settings and on the bot form are gone; an old saved pin is moved
   once into the person's profile (which the model reads) and the setting returns to "auto";
3. when a language must still be named (a voice call, an explicit request), each of the ~35 known
   languages is named correctly via `lang_registry.get` instead of defaulting to Vietnamese;
4. Japanese, Korean or Thai replies are no longer read out by the owner's Vietnamese voice.
"""

from _paths import ROOT, SERVER  # noqa: E402
import contextlib
import os
import sys
import tempfile
from pathlib import Path

SANDBOX = Path(tempfile.mkdtemp(prefix='naota-any-lang-'))
SANDBOX_LAYOUT = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('BRAIN_PATH', 'brain'),
    ('SOURCES_PATH', 'sources'),
    ('NAOTA_SESSIONS_DB', 'sessions.sqlite3'),
)
for env_name, sub_path in SANDBOX_LAYOUT:
    os.environ[env_name] = str(SANDBOX / sub_path)

with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import chatbot_runtime  # noqa: E402
import config  # noqa: E402
import context_compiler  # noqa: E402
import lang  # noqa: E402
import lang_registry  # noqa: E402
import main  # noqa: E402
import memory_control  # noqa: E402
import phien_am  # noqa: E402

failed_checks = []


def check(label, passed, detail=''):
    if passed:
        print('ok   ' + label)
        return
    print('FAIL ' + label + (f'  [{detail}]' if detail else ''))
    failed_checks.append(label)


def repo_text(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


def pin_reply_lang(code):
    """Store a reply-language pin the way an older Settings page would have."""
    settings = config.read_settings()
    settings.setdefault('locale', {})['reply_lang'] = code
    config.write_settings(settings)


EM_DASH = '\u2014'
EN_DASH = '\u2013'
SALES_QUESTION_VI = 'cho anh xem doanh thu tháng này'
SALES_QUESTION_JA = '今日の売上はいくらですか'
JA_NUDGE = '日本語で答えてください。'

# Part 1: the language catalog itself.
known_codes = lang_registry.reply_codes()
check('the catalog names 30 or more reply languages', len(known_codes) >= 30, len(known_codes))
check('Vietnamese and English are in the catalog', 'vi' in known_codes and 'en' in known_codes)
for code in known_codes:
    entry = lang_registry.reply_info(code)
    check(
        f'{code}: English name, native name and nudge are all filled in',
        bool(entry.english and entry.native and entry.nudge),
    )
    check(
        f'{code}: nudge and native name contain no long dashes',
        EM_DASH not in entry.nudge + entry.native and EN_DASH not in entry.nudge,
    )
check(
    'each language carries its Edge voice locale',
    lang_registry.reply_info('ja').edge == 'ja-JP'
    and lang_registry.reply_info('vi').edge == 'vi-VN',
)
CODE_NORMALISATION = (
    ('ja-JP', 'ja'),
    ('ZH_hant', 'zh-tw'),
    ('zh-HK', 'zh-tw'),
    ('zh-CN', 'zh'),
    ('pt-BR', 'pt'),
    ('fil', 'tl'),
    ('nb', 'no'),
    ('EN-us', 'en'),
    ('xx', ''),
    ('', ''),
    ('auto', ''),
)
for given, expected in CODE_NORMALISATION:
    normalised = lang_registry.reply_code(given)
    check(f'reply_code({given!r}) == {expected!r}', normalised == expected, normalised)
check(
    'get() on an unknown code returns the default language',
    lang_registry.get('xx').code == lang_registry.MAC_DINH,
)
check(
    'a language with no clock wording of its own borrows English, not Vietnamese',
    lang_registry.get('ja').code == 'en',
)

# Part 2: "answer in X" inside a message is left to the model; the server pins nothing.
LANGUAGE_REQUESTS = (
    'tiếng Nhật nhé',
    'Japanese please',
    'nói tiếng Hàn đi em',
    'auf Deutsch bitte',
    'en español por favor',
    'French pls',
    'trả lời bằng tiếng Pháp',
    'viết caption bằng tiếng Nhật',
)
for request in LANGUAGE_REQUESTS:
    decision = lang.resolve(turn_text=request)
    check(
        f'left to the model, no pin: {request}',
        decision.theo_nguoi_dung and decision.capsule_lang == '',
        decision,
    )

# Part 3: wherever a pin does exist, it names the right language.
for pin_source in ('channel_default', 'brain_pin'):
    decision = lang.resolve(turn_text=SALES_QUESTION_VI, **{pin_source: 'ja'})
    check(
        f'{pin_source}=ja pins Japanese',
        decision.lang == 'ja' and not decision.theo_nguoi_dung,
        decision,
    )
call_decision = lang.resolve(
    turn_text=SALES_QUESTION_VI,
    channel_default=lang.call_language(SALES_QUESTION_JA, ''),
)
language_block = lang.khoi_ngon_ngu(call_decision)
check(
    'a Japanese call names Japanese together with its native name',
    'Reply language: Japanese (日本語, ja), the language of this channel or call.'
    in language_block,
    language_block,
)
check('the block closes with the Japanese nudge', language_block.rstrip().endswith(JA_NUDGE))
check(
    'no Vietnamese pin is hiding under the Japanese one',
    'Vietnamese' not in language_block.split('\n')[3],
)
capsule_ja = context_compiler._cau_ngon_ngu('ja')
check(
    'the capsule sentence names Japanese', 'Japanese (ja)' in capsule_ja and JA_NUDGE in capsule_ja
)
plain_japanese = lang.resolve(turn_text=SALES_QUESTION_JA)
check(
    'a message written in Japanese is followed by the model without a named pin',
    plain_japanese.theo_nguoi_dung and plain_japanese.capsule_lang == '',
    plain_japanese,
)
check(
    'a Japanese voice call pins Japanese',
    lang.call_language(SALES_QUESTION_JA, 'ja-JP') == 'ja',
)
check(
    'a call heard as Korean, with no transcript, pins Korean',
    lang.call_language('', 'ko-KR') == 'ko',
)

# Part 4: Settings only change the interface, and bots follow their customer.
main_src = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
console_js = repo_text('dashboard', 'console.js')
chatbots_js = repo_text('dashboard', 'chatbots.js')
check(
    'Settings has no reply-language picker',
    'vpReplyLang' not in console_js and 'reply_lang:' not in console_js,
)
check(
    'the bot form has no language picker',
    'cbNgonNgu' not in chatbots_js and 'ngon_ngu:' not in chatbots_js,
)
check('the server no longer ships a reply-language list', 'reply_lang_list' not in main_src)
check(
    'a stale page posting a pin gets it reset to auto',
    'locale["reply_lang"] = "auto"' in main_src,
)
check(
    'no chat turn takes its reply language from Settings',
    'reply_pref=_lc.get("reply_lang")' not in main_src
    and '_lc_kenh.get("reply_lang")' not in main_src,
)
check('no chat turn reads a pin from the bot record', '(bot or {}).get("ngon_ngu")' not in main_src)
legacy_bot_prompt = chatbot_runtime.build_bot_prompt({'name': 'Shop', 'ngon_ngu': 'ja'})
check(
    'an old bot record pinned to Japanese now follows the customer instead',
    'ngôn ngữ khách đang nhắn' in legacy_bot_prompt and '日本語' not in legacy_bot_prompt,
    legacy_bot_prompt[-200:],
)

# An old pin is moved into the profile exactly once, and the setting goes back to "auto".
memory_control.write_profile('Call me Mai.')
pin_reply_lang('en')
check('the migration picks up an English pin', main.migrate_reply_lang_to_profile() == 'en')
profile_after = memory_control.read_profile()
check(
    '...appends it to the profile after the text already there',
    profile_after.startswith('Call me Mai.')
    and 'Always reply to me in English, whatever language I write in.' in profile_after,
    profile_after,
)
check(
    '...and resets the setting to auto',
    (config.read_settings().get('locale') or {}).get('reply_lang') == 'auto',
)
check(
    'a second migration run is a no-op',
    main.migrate_reply_lang_to_profile() == '' and memory_control.read_profile() == profile_after,
)
pin_reply_lang('ja')
main.migrate_reply_lang_to_profile()
check(
    'a Japanese pin lands in the profile under its English name',
    'Always reply to me in Japanese' in memory_control.read_profile(),
)
check(
    'the system prompt includes the profile on every turn',
    'Always reply to me in Japanese' in main.build_system_prompt('brain'),
)
memory_control.write_profile('')
check(
    'the server runs the migration at startup',
    'await asyncio.to_thread(migrate_reply_lang_to_profile)' in main_src,
)

# Part 5: background work.
check(
    'the four background features all build the language-aware prompt',
    main_src.count('build_system_prompt=_background_system_prompt') == 4
    and 'build_system_prompt=build_system_prompt' not in main_src,
)
background_decision = main._background_lang_decision()
check(
    'background work follows the language of the task itself',
    background_decision.theo_nguoi_dung,
    background_decision,
)
background_prompt = main._background_system_prompt('brain')
check(
    '...and its prompt says so rather than pinning Vietnamese',
    "language of the user's latest message" in background_prompt
    and 'Reply language:' not in background_prompt,
)

# Part 6: the read-aloud voice matches the language of the reply.
HOAI_MY = 'vi-VN-HoaiMyNeural'
NAM_MINH = 'vi-VN-NamMinhNeural'
EMMA_MULTI = 'en-US-EmmaMultilingualNeural'
JA_SENTENCE = '今日は晴れです。'
FR_SENTENCE = 'Ça va très bien, merci.'


def chosen_voice(text, picked_voice):
    return phien_am.speech_plan(text, picked_voice)[1]


SWAPPED_VOICES = (
    ('Japanese on the female Vietnamese voice: Nanami', JA_SENTENCE, HOAI_MY, 'ja-JP-NanamiNeural'),
    ('...on the male Vietnamese voice: Keita', JA_SENTENCE, NAM_MINH, 'ja-JP-KeitaNeural'),
    ('Korean: SunHi', '안녕하세요 반갑습니다', HOAI_MY, 'ko-KR-SunHiNeural'),
    ('Thai: Premwadee', 'สวัสดีครับ ยินดีต้อนรับ', HOAI_MY, 'th-TH-PremwadeeNeural'),
    ('Chinese: Xiaoxiao', '你好，今天天气很好', HOAI_MY, 'zh-CN-XiaoxiaoNeural'),
    ('Russian: Svetlana', 'Привет, как дела у тебя', HOAI_MY, 'ru-RU-SvetlanaNeural'),
    ('French on a Vietnamese voice: the multilingual voice', FR_SENTENCE, HOAI_MY, EMMA_MULTI),
)
for label, text, picked_voice, expected_voice in SWAPPED_VOICES:
    check(label, chosen_voice(text, picked_voice) == expected_voice)
check(
    'a multilingual voice stays for every language',
    chosen_voice(JA_SENTENCE, EMMA_MULTI) == EMMA_MULTI
    and chosen_voice(FR_SENTENCE, EMMA_MULTI) == EMMA_MULTI,
)
KEPT_VOICES = (
    ('a voice already in the reply language is kept', FR_SENTENCE, 'fr-FR-DeniseNeural'),
    ('a voice outside Edge is never replaced', 'Hola, ¿cómo estás hoy?', 'alloy'),
)
for label, text, picked_voice in KEPT_VOICES:
    check(label, chosen_voice(text, picked_voice) == picked_voice)
check(
    'text in another language is passed through unchanged',
    phien_am.speech_plan(JA_SENTENCE, HOAI_MY)[0] == JA_SENTENCE,
)

print()
if not failed_checks:
    print('All checks passed.')
else:
    print(f'FAIL: {len(failed_checks)} check(s)')
    sys.exit(1)
