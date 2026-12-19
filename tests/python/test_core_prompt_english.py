"""Every rule Naota hands the model is written in English; users may still chat in any language.

    python tests/run.py core_prompt_english      (no network)

Background (owner, 2026-11-15: "translate the rest of the Naota core into English, carefully,
without breaking anything"). CLAUDE.md had been English for a while, yet roughly 10,000
characters around it were not: the channel rules, the token-saving capsule, the agentic paths,
the skill router, the Naota Core role and a dozen small blocks. Those are the last words the model
reads before answering, so an English speaker received a prompt that was about a quarter
Vietnamese (with mình/bạn examples) and Naota slid into Vietnamese replies.

Vietnamese that is kept on purpose, and whitelisted here:
- `# === ... ===` block headers, because `context_runtime` sizes blocks by them and CLAUDE.md
  refers to them by name;
- labels the program itself emits or parses: `[Phiên chat: ...]`, `[Giờ gửi tin này: ...]`,
  `[NGỮ CẢNH GIAO DIỆN: ...]` with `trang=`, `chọn=`, `ngắt_lời=`, `kênh=giọng`;
- Vietnamese page names printed beside the English ones ("the Tasks page (Nhiệm vụ)"), since the
  interface ships in both languages.
Data is not rules: memory, profiles, skill descriptions and tool output keep their own language.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import re
import sys
import tempfile
from pathlib import Path

SANDBOX = Path(tempfile.mkdtemp(prefix='naota-core-english-'))
SANDBOX_ENV = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('BRAIN_PATH', 'brain'),
    ('SOURCES_PATH', 'sources'),
    ('NAOTA_SESSIONS_DB', 'sessions.sqlite3'),
)
for env_name, sub_path in SANDBOX_ENV:
    os.environ[env_name] = str(SANDBOX / sub_path)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_context  # noqa: E402
import compaction  # noqa: E402
import context_compiler as cc  # noqa: E402
import context_runtime  # noqa: E402
import naota_core  # noqa: E402
import lang  # noqa: E402
import main_attachment_rendering as A  # noqa: E402
import main_prompt_rendering as R  # noqa: E402
import memory_control  # noqa: E402
import project_context  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


VIETNAMESE_LETTER = re.compile(
    r'[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]', re.I
)
WHITELISTED_PHRASES = (
    '`# === NGÔN NGỮ ===`',
    '(Nhiệm vụ)',
    '(Kết nối)',
    '"AI tự vận hành"',
    '`[NGỮ CẢNH GIAO DIỆN: ...]`',
    '`[Phiên chat: web:<id>]`',
    '`trang=`',
    '`chọn=`',
    '`ngắt_lời=`',
    '`kênh=giọng`',
    '`[Giờ gửi tin này: ...]`',
)


def leftover_vietnamese(text: str) -> list:
    """Words still carrying Vietnamese letters after headers and whitelisted labels are dropped."""
    kept_lines = [line for line in text.splitlines() if not line.startswith('# ===')]
    remaining = '\n'.join(kept_lines)
    for phrase in WHITELISTED_PHRASES:
        remaining = remaining.replace(phrase, ' ')
    return [word for word in re.findall(r'\S+', remaining) if VIETNAMESE_LETTER.search(word)]


def assert_english(label: str, text: str):
    leftovers = leftover_vietnamese(text)
    check(f'{label}: written in English', bool(text.strip()) and not leftovers, leftovers[:12])
    has_dash = chr(0x2014) in text or chr(0x2013) in text
    check(f'{label}: no em or en dash', not has_dash)


# Part 1: the channel block, for each channel and both ways the session id can travel.
CHANNEL_CASES = (
    ('telegram', {'chat_id': 7, 'chat_type': 'group', 'chat_title': 'Shop', 'user_name': 'An'}),
    ('telegram', {'chat_id': 7}),
    ('zalo', {'chat_id': 'zalo:1', 'chat_type': 'group'}),
    ('zalo', {'chat_id': 'zalo:1'}),
    ('slack', {'chat_id': 'slack:1', 'chat_type': 'group'}),
    ('whatsapp', {'chat_id': 'whatsapp:1'}),
    ('discord', {'chat_id': 'discord:1'}),
    ('lark', {'chat_id': 'lark:1'}),
    ('cli', {'host': 'mac'}),
    ('dashboard', {'session_id': 's1'}),
)
for source, chat_meta in CHANNEL_CASES:
    for id_in_turn in (False, True):
        for brain_root in ('/b', None):
            rendered = channel_context.build_channel_block(
                source,
                chat_meta,
                telegram_running=True,
                brain_root=brain_root,
                session_in_turn=id_in_turn,
            )
            assert_english(
                f'channel {source} (session line {id_in_turn}, brain {bool(brain_root)})',
                rendered,
            )

dashboard_block = channel_context.build_channel_block('dashboard', {'session_id': 's1'})
check(
    'the channel header stays (context_runtime measures it)',
    '# === KÊNH HỘI THOẠI HIỆN TẠI' in dashboard_block,
)
last_word = channel_context.LANGUAGE_LAST_WORD
check(
    'the closing line says the language of the rules is no hint',
    dashboard_block.rstrip().endswith(last_word) and 'their language is no hint' in last_word,
)
check(
    "reminders follow the owner's time zone, not a fixed Vietnam time",
    "owner's time zone" in channel_context.build_channel_block('telegram', {'chat_id': 1})
    and 'Vietnam time' not in channel_context.build_channel_block('telegram', {'chat_id': 1}),
)

# Part 2: the token-saving capsule.
assert_english('Core Contract', cc.CORE_CONTRACT)
assert_english('stable clock note', cc.STABLE_CLOCK_NOTE)
check(
    'the clock note names both header labels',
    '[Giờ gửi tin này:' in cc.STABLE_CLOCK_NOTE
    and '[This message was sent at:' in cc.STABLE_CLOCK_NOTE,
)
for channel in ('dashboard', 'telegram', 'cli', 'slack', 'whatsapp', 'discord', 'lark', 'web'):
    assert_english(
        f'capsule channel contract {channel}', cc.ContextCompiler._channel_contract(channel)
    )
    assert_english(
        f'capsule output contract {channel}', cc.ContextCompiler._output_contract_text(channel)
    )

# The capsule sizes itself by characters (HeuristicTokenizer, 3 per token) and its required part
# must fit a tight budget (Groq's 12,000 TPM plan). The English wording may not be longer than the
# Vietnamese it replaced.
required_parts = (
    cc.CORE_CONTRACT,
    cc.ContextCompiler._channel_contract('dashboard'),
    cc.ContextCompiler._output_contract_text('dashboard'),
    cc.STABLE_CLOCK_NOTE,
)
required_chars = sum(len(part) for part in required_parts)
check(
    "the capsule's required text is no longer than the Vietnamese one (1,737 characters)",
    required_chars <= 1737,
    required_chars,
)

compiler_source = (Path(SERVER) / 'context_compiler.py').read_text(encoding='utf-8')
ENGLISH_ROUND_TEXTS = (
    'Current objective:',
    'This is a read-only planner.',
    'This is the final synthesis round of a read-only',
    'This is the final synthesis round of a multi-step',
    'Planner contract: this is an argument-filling round.',
    'The sources below CONTRADICT each other',
)
for round_text in ENGLISH_ROUND_TEXTS:
    check(f'capsule round in English: {round_text[:40]}', round_text in compiler_source)
check(
    'no Vietnamese round text left in the compiler',
    'Mục tiêu hiện tại' not in compiler_source and 'Đây là vòng tổng hợp' not in compiler_source,
)

# Part 3: the blocks that make up the main prompt.
sample_inventory = {
    'agents': [{'name': 'Writer'}],
    'skills': [{'group': 'Sales', 'enabled': True}],
    'workflows': [],
    'loops': [{'name': 'Daily', 'enabled': True}],
    'plugins': [{'name': 'Clock', 'loaded': True, 'tools': ['now']}],
}
long_fact_line = '- [Fact](facts/fact.md) - ' + 'long detail ' * 30 + '\n'
PROMPT_BLOCKS = (
    (
        'agentic paths',
        lambda: R.render_agentic_paths(
            '/b', '/b/agents', '/b/workflows', '/b/Naota/loops', '/b/skills'
        ),
    ),
    ('capability summary', lambda: R.render_capability_summary(sample_inventory)),
    (
        'skill router',
        lambda: R.render_skill_router(
            [{'slug': 'mail', 'name': 'Mail', 'description': 'Write email'}],
            skills_dir='/b/skills',
            hidden_count=3,
        ),
    ),
    ('usage block', lambda: R.render_usage_block({'in': 10, 'out': 2, 'turns': 1, 'cost': 0.1})),
    ('profile block', lambda: R.render_profile_block('Call me Mai.')),
    (
        'memory index notes',
        lambda: R.render_memory_block('- [Fact](facts/fact.md) - detail\n' * 400, memory_cap=600),
    ),
    ('memory shortened note', lambda: R.fit_memory_index(long_fact_line, 120)),
    ('learning off note', lambda: memory_control.LEARNING_OFF_NOTE),
)
for block_label, render in PROMPT_BLOCKS:
    assert_english(block_label, render())

MEASURED_HEADERS = (
    ('BỘ NHỚ DÀI HẠN', lambda: R.render_memory_block('x', memory_cap=10)),
    ('LỚP AGENTIC', lambda: R.render_agentic_paths('/b', 'a', 'w', 'l', 's')),
    ('SKILL KHẢ DỤNG', lambda: R.render_skill_router([], skills_dir='/s', hidden_count=1)),
    ('MỨC DÙNG HÔM NAY', lambda: R.render_usage_block({'in': 1})),
)
runtime_markers = [marker for _, marker in context_runtime._SYSTEM_MARKERS]
for header, render in MEASURED_HEADERS:
    expected_marker = f'# === {header}'
    check(f"header '{header}' still starts its block", expected_marker in render())
    check(f"header '{header}' is still a measured marker", expected_marker in runtime_markers)

# Part 4: attachments, project lessons, Naota Core and compaction.
asset_lines, asset_sections = A.render_attachment_lists(
    [
        {'name': 'a', 'path': 'a.md', 'pinned': True},
        {'name': 'd', 'path': 'd/'},
        {'name': 'b', 'path': 'b.png', 'pinned': True},
    ],
    [{'url': 'https://x.y', 'pinned': True}],
    ['text'],
    list_max=10,
    allowed_suffixes={'.md'},
    file_max=100,
    total_max=100,
)
assert_english('project documents', A.render_project_assets(asset_lines, asset_sections))
assert_english('chat documents', A.render_session_assets(asset_lines, asset_sections))
assert_english(
    'project lessons guide',
    project_context.LEARN_GUIDE + project_context.BLOCK_NOTE + project_context.AGENT_GUIDE,
)
learn_guide_len = len(project_context.LEARN_GUIDE)
check('the project lessons guide stays short', learn_guide_len <= 650, learn_guide_len)

assert_english('Naota Core role', naota_core.definition()['body'])
core_block_len = len(naota_core.prompt_block())
check('the Naota Core role stays small', core_block_len < 2600, core_block_len)
assert_english('Naota Core naming lines', naota_core.identity_block(None))

short_history = [{'role': 'user', 'content': 'hi'}, {'role': 'assistant', 'content': 'hello'}] * 3
resume_text = compaction.bootstrap_prompt(short_history, 'next', max_chars=1000)
for program_marker in (
    '[KHÔI PHỤC NGỮ CẢNH HỘI THOẠI]',
    '[HẾT LỊCH SỬ]',
    compaction.CURRENT_REQUEST_MARKER,
):
    resume_text = resume_text.replace(program_marker, '')
assert_english('resume wrapper', resume_text)
single_turn_resume = compaction.bootstrap_prompt([{'role': 'user', 'content': 'x'}], 'y')
check(
    'the resume markers other code looks for are unchanged',
    compaction.CURRENT_REQUEST_MARKER == '[YÊU CẦU HIỆN TẠI]'
    and single_turn_resume.startswith('[KHÔI PHỤC NGỮ CẢNH HỘI THOẠI]'),
)

# Part 5: the language block now knows the rules themselves are English.
auto_language = lang.khoi_ngon_ngu(lang.resolve(turn_text='show me the revenue'))
check(
    'the language block no longer calls the prompt Vietnamese',
    'These rules are in English' in auto_language and 'Much of this prompt' not in auto_language,
)

print()
if failures:
    print(f'FAIL: {len(failures)} check(s)')
    sys.exit(1)
print('All checks passed.')
