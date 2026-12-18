"""Answers in the web chat must be EASY TO READ, not one block of prose.

    python tests/run.py chat_de_doc

The problem seen: long answers in the chat came out as paragraph after paragraph
of prose, with no bullets, no headings, nothing for the eye to hold on to. The
reason: Naota had been tuned to sound good read aloud (voice), but it is now
mostly used as a chat, and unbroken prose renders very hard to read.

At the root was a real rule in CLAUDE.md: "KHÔNG dùng bảng markdown, dấu gạch
ngang dày, hay header khi báo cáo trong chat. Prose ngắn gọn". It was written for
the voice era and was right then. But it banned the whole formatting toolkit on a
channel that renders full markdown, and the dashboard's speaker button already
strips markdown before reading (`dashboard/voice.js::_cleanForTTS`), so the
worry about spoiling the voice no longer holds.

Three layers had to change together; miss one and that path falls back to the
old behaviour:
  1. CLAUDE.md, the base rules loaded into every turn of every engine.
  2. `channel_context.build_channel_block("dashboard")`, the channel block. It
     sits LAST in the system prompt, so it has the loudest voice when the model
     decides how to lay out an answer.
  3. `context_compiler`, because the token-saving path skips CLAUDE.md and only
     has the capsule.

And an opposite rule that matters just as much: loosening things for the web
must NOT spill over to plain-text channels. Telegram and Zalo cannot draw tables,
and the terminal renders nothing at all. The last group of checks guards that,
since it is the regression most likely to slip in when someone relaxes the
formatting rules.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-dedoc-'))

import channel_context  # noqa: E402
import context_compiler  # noqa: E402

_failed_names = []


def check(name, cond) -> None:
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failed_names.append(name)


CLAUDE_MD = (ROOT / 'CLAUDE.md').read_text(encoding='utf-8')
VOICE_JS = (ROOT / 'dashboard' / 'voice.js').read_text(encoding='utf-8')
compiler = context_compiler.ContextCompiler

web_block = channel_context.build_channel_block('dashboard', {'session_id': 's1'})
telegram_block = channel_context.build_channel_block('telegram', {'chat_id': '42'})
zalo_block = channel_context.build_channel_block('zalo', {'chat_id': 'z1'})
cli_block = channel_context.build_channel_block('cli', {'host': 'may-chu'})


# Part 1: CLAUDE.md no longer bans the formatting toolkit.
# CANARY on the exact old sentence. It is what produced the walls of text in
# practice, so if it comes back the problem comes back, whatever the rest of the
# file says.
check(
    'CANARY: the old ban is gone from CLAUDE.md',
    'KHÔNG dùng bảng markdown, dấu gạch ngang dày, hay header khi báo cáo trong chat'
    not in CLAUDE_MD,
)

# CLAUDE.md is now in ENGLISH, so look for the English wording; the rule is the same.
for phrase in ('bullets', 'Bold what people scan for', '###', 'Short paragraphs'):
    check(f"CLAUDE.md teaches '{phrase}'", phrase in CLAUDE_MD)
check(
    'CLAUDE.md says TTS strips markdown (no more excuse to write badly for voice)',
    'TTS' in CLAUDE_MD and 'strips markdown' in CLAUDE_MD,
)
check(
    'CLAUDE.md still stops small points being blown up into reports',
    'Structure serves length' in CLAUDE_MD,
)
# An old memory saying "dislikes markdown tables" is loaded into EVERY turn and
# would quietly pull behaviour back unless the new rule says which one wins.
check(
    'CLAUDE.md deals with the old formatting memory (the new rule wins)',
    'memory' in CLAUDE_MD and 'beats that memory' in CLAUDE_MD,
)
check('the em dash ban is intact', 'NEVER use the em dash character' in CLAUDE_MD)
check('CLAUDE.md itself has no em dash', '\u2014' not in CLAUDE_MD)


# Part 2: the basis for the rule, that TTS really strips markdown before reading.
# If this broke, the rule above would be an empty promise and a user pressing
# the speaker would hear "hash hash hash revenue" instead of "revenue". Take the
# part AFTER the last mention: the name appears first where it is called and
# later where it is defined.
tts_cleaner = VOICE_JS.split('_cleanForTTS')[-1] if '_cleanForTTS' in VOICE_JS else ''
check('voice.js has the _cleanForTTS filter', bool(tts_cleaner))
for label, pattern in (
    ('TTS strips markdown headings', '#{1,6}'),
    ('TTS strips bullet marks', '[-*•]'),
    ('TTS strips bold text', '\\*\\*(.+?)\\*\\*'),
    ('TTS strips markdown table cells', '\\|'),
):
    check(label, pattern in tts_cleaner)


# Part 3: the dashboard channel block teaches layout, since it comes last in the
# prompt. The block is English since 2026-11-15 (the core prompt is English;
# people still write in any language).
check(
    'the web block has a whole layout section', 'How to lay out answers in this chat' in web_block
)
check('web: says the chat renders full markdown', 'renders FULL markdown' in web_block)
for phrase in ('bullets', 'bold', '###', 'tables'):
    check(f"web: teaches '{phrase}'", phrase in web_block.lower() or phrase in web_block)
check('web: names the actual problem (unbroken prose)', 'unbroken prose paragraphs' in web_block)
check(
    'web: reassures about the voice so it does not clamp down again', 'strips markdown' in web_block
)
check(
    'web: still asks for brevity, formatting is no excuse to write more',
    'voice of a person speaking' in web_block and 'write longer' in web_block,
)
check('the web block has no em dash', '\u2014' not in web_block)


# Part 4: the token-saving path (capsule) says the same thing. This path does NOT
# read CLAUDE.md. Forgetting it would bring prose back as soon as "Siêu tiết kiệm"
# is switched on, and the user could never guess why the same question gets two
# different layouts.
web_capsule = compiler._channel_contract('dashboard')
check('web capsule: teaches short paragraphs', 'paragraphs of 1-3 sentences' in web_capsule)
check('web capsule: teaches bullets', 'bullets' in web_capsule)
check('web capsule: allows a table when comparing', 'a table when comparing' in web_capsule)
answer_rules = compiler._output_contract_text('dashboard')
check(
    "the 'How to answer' section is still there (the Core Contract points to it)",
    'How to answer' in answer_rules,
)
check("the 'How to answer' section now has layout rules", 'bullets' in answer_rules)
check('the capsule has no em dash', '\u2014' not in web_capsule and '\u2014' not in answer_rules)


# Part 5: loosening for the web must NOT spill over to plain-text channels.
check('Telegram: tables still banned', 'do not use tables' in telegram_block)
check('Zalo: tables still banned', 'do not use tables' in zalo_block)
check('CLI: tables still banned', 'NEVER use tables' in cli_block)
check(
    'CLI: embedded images and markdown links still banned',
    'do not embed images' in cli_block and 'do not use markdown links' in cli_block,
)
check(
    'Telegram capsule: tables still banned',
    'no Markdown tables' in compiler._channel_contract('telegram'),
)
check(
    'CLI capsule: tables still banned',
    'NO Markdown tables' in compiler._channel_contract('cli'),
)
for channel_name, block in (('Telegram', telegram_block), ('Zalo', zalo_block), ('CLI', cli_block)):
    check(f'{channel_name}: bullets are still allowed for lists', '`- ` bullets' in block)
check(
    'CLI: does not teach ** for bold',
    not re.search(r'bold[^.\n]*\*\*', cli_block) and 'do not wrap words in `**`' in cli_block,
)


if _failed_names:
    raise SystemExit(f'\nFAIL - test_chat_de_doc: {len(_failed_names)} lỗi')
print('\nOK - test_chat_de_doc: tất cả pass')
