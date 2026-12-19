"""Reply language is the model's call; Naota just has to stop nudging it toward Vietnamese.

    python tests/run.py reply_language_model_led      (no network)

Background, 2026-11-15: a community user on the Claude Code engine (Sonnet) had asked for English
from day one and still had to repeat it more than ten times; the screenshot shows an English chat
answered in Vietnamese with mình/bạn and her reply "Shit. English pls!".

The owner ruled the same day that Claude and ChatGPT already mirror the user's language, so the
server must not pass a language variable or pin anything from its own reading of "English pls".
The fix went after everything that leaned on the model in Vietnamese:

1. The language block used to be Vietnamese and only said "follow the last message", with no word
   about a language the person had STATED (profile, memory, earlier turns). Now it is English and
   covers that.
2. About 10,000 characters of Vietnamese channel rules with mình/bạn samples followed it. A fixed
   English closing line now points back to the language rule (the rules went English that same
   day too, see tests/python/test_core_prompt_english.py).
3. Dashboard context blocks such as [FILE ĐANG MỞ ...] made the detector read English as
   Vietnamese. Detection now looks only at what the person typed.
4. The fast-path capsule used to name a GUESS (the UI language for "ok do 2"); it names a pin only.
5. The usage line on the first turn was Vietnamese for everyone.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import inspect
import os
import sys
import tempfile
from pathlib import Path

SCRATCH = Path(tempfile.mkdtemp(prefix='naota-reply-lang-'))
ENV_LAYOUT = [
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('BRAIN_PATH', 'brain'),
    ('SOURCES_PATH', 'sources'),
    ('NAOTA_SESSIONS_DB', 'sessions.sqlite3'),
]
for env_name, sub_path in ENV_LAYOUT:
    os.environ[env_name] = str(SCRATCH / sub_path)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_context  # noqa: E402
import context_compiler  # noqa: E402
import lang  # noqa: E402
import main  # noqa: E402

failed = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(f"{'ok  ' if passed else 'FAIL'} {label}{suffix}")
    if not passed:
        failed.append(label)


def server_source(file_name):
    return (Path(SERVER) / file_name).read_text(encoding='utf-8')


MAIN_PY = server_source('main.py')

# ---- 1. the server never pins a language from its own guess -----------------------------------

unpinned_samples = [
    'Shit. English pls!',
    'English please',
    'tiếng Anh nhé',
    'ok do 2',
    'please show me the cost breakdown in detail',
    'anh muốn xem doanh thu tháng này',
]
for sample in unpinned_samples:
    decision = lang.resolve(turn_text=sample)
    check(
        f'left to the model, no pin: {sample}',
        decision.theo_nguoi_dung and decision.capsule_lang == '',
        decision,
    )

# Since 0.35.0 a plain "answer in English" steers just that turn (over a Settings pin), and
# nothing is remembered: the following turn is decided from scratch.
decision = lang.resolve(turn_text='always answer me in English please', reply_pref='vi')
check(
    'an explicit command steers only its own turn, as it always has',
    decision.source == 'turn' and decision.lang == 'en',
    decision,
)
check(
    'resolve() takes no conversation pin',
    'conversation_pin' not in inspect.signature(lang.resolve).parameters,
)
check(
    'no stored per-chat language and no per-turn language line',
    'conversation_pin' not in MAIN_PY
    and 'turn_line' not in MAIN_PY
    and 'reply_lang' not in server_source('sessions.py'),
)
header = main._turn_facts_header('brain', 'sess-1', 'en', first=False)
check(
    'the Claude Code turn header has no language instruction',
    '[Answer in' not in header and 'Trả lời bằng' not in header,
    header,
)

# ---- 2. the wording of the rule the model sees -----------------------------------------------

follow_block = lang.khoi_ngon_ngu(lang.resolve(turn_text='show me the revenue by channel'))
check(
    'the header CLAUDE.md and the token meter look for is still there',
    '# === NGÔN NGỮ ===' in follow_block,
)
check(
    'it says to mirror the latest message', "language of the user's latest message" in follow_block
)
check(
    'a language the user STATED outranks the latest message',
    'has STATED wins over that rule' in follow_block,
    follow_block,
)
check(
    'profile, memory and earlier turns are all named',
    all(phrase in follow_block for phrase in ('profile', 'memory', 'earlier in this conversation')),
)
check(
    'it warns that surrounding Vietnamese is not a hint',
    'NEVER a hint about the reply language' in follow_block,
)
check(
    'an ALWAYS language is to be saved as a preference memory',
    '`preference` memory' in follow_block,
)
check('the follow-the-user block names no language', 'Reply language:' not in follow_block)

command_block = lang.khoi_ngon_ngu(lang.resolve(turn_text='please answer in English', ui_lang='vi'))
check(
    'an explicit command is spelled out with its reason',
    'Reply language: English (en), asked for in this message.' in command_block,
    command_block,
)
check(
    '... while leaving room to switch again',
    'If the user now asks for another language, use that one.' in command_block,
)
check(
    '... and closing with a nudge in that language',
    command_block.rstrip().endswith('Answer in English.'),
)

# 2026-11-16 owner screenshot: a Vietnamese user's Claude Code turn wrote its in-between notes in
# English, so both blocks must cover those notes too.
EM_DASH = '\u2014'
EN_DASH = '\u2013'
for kind, block_text in [('auto', follow_block), ('pinned', command_block)]:
    check(
        f'{kind} block is free of em and en dashes',
        EM_DASH not in block_text and EN_DASH not in block_text,
    )
    check(
        f'{kind} block mentions the notes between tool calls',
        'the notes you write between tool calls' in block_text
        and 'Code, logs and tool results' in block_text,
        block_text,
    )
check(
    'the channel block closing line repeats it',
    'your notes between tool calls included' in channel_context.LANGUAGE_LAST_WORD,
)

# ---- 3. the long Vietnamese channel block hands back to the language rule ---------------------

dashboard_block = channel_context.build_channel_block(
    'dashboard', {'session_id': 's'}, brain_root='/tmp/b', session_in_turn=True
)
check(
    'the dashboard channel block finishes on the language line',
    dashboard_block.rstrip().endswith(channel_context.LANGUAGE_LAST_WORD),
)
check(
    'every channel gets the identical closing line, so the prompt cache holds',
    channel_context.LANGUAGE_LAST_WORD
    in channel_context.build_channel_block('telegram', {'chat_id': 1}),
)

# ---- 4. Naota's own wrapper blocks do not sway detection --------------------------------------

wrapper_blocks = [
    '[FILE ĐANG MỞ trong trình sửa của Naota: notes/x.md]\n\n',
    '[NGỮ CẢNH GIAO DIỆN: trang=tasks]\n\n',
    '[File đính kèm để ĐỌC (đường dẫn):\n- /tmp/a.png\n]\n\n',
]
for wrapper in wrapper_blocks:
    tag = repr(wrapper[:18])
    wrapped = wrapper + 'Can you summarize these tasks for me?'
    check(
        f'the whole message with {tag} still detects as Vietnamese', lang.detect(wrapped)[0] == 'vi'
    )
    own_words = main._lang_turn_text(wrapped)
    check(
        f'the typed words alone detect as English: {tag}',
        lang.detect(own_words)[0] == 'en',
        own_words,
    )
check(
    'a message made only of a block is not emptied',
    main._lang_turn_text('[NGỮ CẢNH GIAO DIỆN: trang=x]') != '',
)
check(
    "both turn handlers detect on the user's own words",
    MAIN_PY.count('turn_text=_lang_turn_text(') == 2,
)

# ---- 5. a capsule carries a pin, not a guess --------------------------------------------------

check(
    'capsule names the language of an explicit command',
    lang.resolve(turn_text='please answer in English').capsule_lang == 'en',
)
check(
    'capsule leaves a short message on a Vietnamese UI unforced',
    lang.resolve(turn_text='ok do 2', ui_lang='vi').capsule_lang == '',
)
check(
    'capsule wording when nothing is pinned',
    context_compiler._cau_ngon_ngu('')
    == "Reply in the user's language, or in one they asked for earlier.",
)
check(
    'the fast paths hand over the capsule language',
    MAIN_PY.count('t.lang.capsule_lang') == 2
    and MAIN_PY.count('lang.lang_cau_hoi, lang.capsule_lang)') == 1,
)
pin_only_markers = [
    'lang="" if self.lang.theo_nguoi_dung else self.lang.lang',
    'lang="" if t.lang.theo_nguoi_dung else t.lang.lang',
]
check(
    'the two Phase 8 prepare calls pass a pin and nothing else',
    sum(MAIN_PY.count(marker) for marker in pin_only_markers) == 2,
)

# ---- 6. usage line on the first turn ----------------------------------------------------------


def fake_usage_summary(*args, **kwargs):
    return {'today': {'total': {'in': 1000, 'out': 50, 'turns': 3}}}


main.usage_store.summary = fake_usage_summary
check(
    'an English turn gets the usage line in English',
    'Usage today' in main._turn_facts_header('brain', '', 'en', first=True),
)
check(
    'a Vietnamese turn keeps it in Vietnamese',
    'Mức dùng hôm nay' in main._turn_facts_header('brain', '', 'vi', first=True),
)

print()
if failed:
    print(f'FAIL: {len(failed)} check(s)')
    sys.exit(1)
print('All checks passed.')
