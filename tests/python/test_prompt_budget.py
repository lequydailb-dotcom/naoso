"""Size limits for the fixed text that is sent along with every chat turn.

    python tests/run.py prompt_budget

Background: while the adaptive runtime was being written precisely to stop the prompt from
growing, `CLAUDE.md` went from 21,479 to 26,505 characters (+23%) and nobody saw it, because no
check was in place. Each extra character here is paid again on every turn, for every model.

The limits come from a calculation rather than preference. Groq's free on_demand tier lets
`llama-3.3-70b-versatile` take 12,000 tokens per minute, and a single Naota turn once weighed
21,446 tokens, so Groq turned it away before any answer. Fixing that was the goal of this work.

Each of the three limits guards something different:
  1. `CLAUDE.md` keeps the legacy path, which is the live one today, from drifting upward.
  2. `CORE_CONTRACT` keeps the gain of the compiled path, the reason Groq is usable at all.
  3. The core tool schemas keep the gain of the lazy tool layer.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import json
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-budget-'))

failed_labels = []


def check(label, passed, note=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if note:
        line += '  ' + note
    print(line)
    if not passed:
        failed_labels.append(label)


def within_limit(label, size, limit, note):
    """One budget line: passes while `size` has not gone past `limit`."""
    check(label, size <= limit, note)


def approx_tokens(chars):
    """Crude token count for mixed Vietnamese and English text, precise enough for a limit."""
    return int(chars / 3.5)


def json_size(items):
    return sum(len(json.dumps(item, ensure_ascii=False)) for item in items)


def percent(part, whole):
    return part * 100.0 / max(1, whole)


# --- 1. CLAUDE.md, the system prompt used by the legacy path --------------------------------
# This number does not move. It once could be raised "for a good reason", with a comment asking
# the next person to trim text instead. That comment lost three times running (21,479 -> 26,505
# -> 30,016 -> 33,600), not out of bad intent: changing one digit is just easier than cutting
# prose, and a comment stops nobody.

# What does stop people is that the value has to match `main.PROMPT_KERNEL_MAX_CHARS`, checked
# right below. Raising it now means touching two files and defending it in both, which is
# enough of a hurdle to make someone pause.

# When the limit is reached, take a section out of the prompt rather than bumping the number:
# - text that only a Claude Code session working on this repo needs belongs in `docs/` (the
#   "Dev conventions" section left that way, leaving a one-line pointer and freeing 1,000+ chars);
# - know-how needed now and then, not on every turn, becomes a skill under `skills/`, which the
#   router only loads when it is called.
# Either way nothing is lost; only its location changes.

# About the numbers. Under `cl100k_base`, 33,369 characters were 6,555 tokens (5.09 chars per
# token), so the English text is longer in characters but shorter in tokens than the earlier
# Vietnamese one (about 8,576 by this file's own ratio, 30,016 / 3.5). `approx_tokens()` is
# calibrated on Vietnamese and overcounts English by about 45%. Keep one ratio anyway: it also
# measures the other sources below, which would otherwise stop being comparable.
# `cl100k_base` belongs to OpenAI, not Claude, so treat it only as a common ruler between two
# versions. To measure again:
#     python -m pip install tiktoken
#     python -c "import tiktoken; print(len(tiktoken.get_encoding('cl100k_base').encode(
#         open('CLAUDE.md', encoding='utf-8').read())))"
# The limit came down to 29,200 once four rarely used sections were reduced to pointers into
# the naota-builder skill (CLAUDE.md 33,591 -> 28,599 chars, from 12,361 to about 10,500 Claude
# tokens).
KERNEL_MAX_CHARS = 29_200

claude_md = (ROOT / 'CLAUDE.md').read_text(encoding='utf-8')
kernel_size = len(claude_md)
within_limit(
    f'CLAUDE.md không vượt {KERNEL_MAX_CHARS:,} ký tự',
    kernel_size,
    KERNEL_MAX_CHARS,
    f'[hiện {kernel_size:,} ký tự ~{approx_tokens(kernel_size):,} token, '
    f'còn {KERNEL_MAX_CHARS - kernel_size:,} ký tự]',
)

# "Dev conventions" now lives outside the prompt, because it serves repo editors and never a
# Naota user; CLAUDE.md keeps a pointer to it. These two guards fail as soon as the target is
# removed or renamed without CLAUDE.md following.
dev_rules_file = ROOT / 'docs' / 'quy-uoc-dev.md'
check('CLAUDE.md vẫn có dòng trỏ tới quy ước dev', 'docs/quy-uoc-dev.md' in claude_md)
check(
    'quy ước dev tồn tại và vẫn giữ luật xí chỗ số phiên bản',
    dev_rules_file.exists() and 'xí chỗ' in dev_rules_file.read_text(encoding='utf-8'),
)

# --- 1b. The frozen limit, plus a measurement of the real total ------------------------------
import main  # noqa: E402

check(
    'trần ở main.py bằng đúng trần ở test này',
    main.PROMPT_KERNEL_MAX_CHARS == KERNEL_MAX_CHARS,
    f'[main.py {main.PROMPT_KERNEL_MAX_CHARS:,}, test {KERNEL_MAX_CHARS:,}]',
)

# The total matters more than the kernel. The kernel is one of roughly seven blocks that make
# up the system prompt, and for a long time it was the only one watched: CLAUDE.md shrank by a
# few hundred characters while the channel block silently passed 7,000. `do_phan_bo_prompt`
# builds the actual prompt and measures it, so the figures are real, not added-up guesses.
PROMPT_TOTAL_MAX_CHARS = 50_000

report = main.do_phan_bo_prompt('brain')
check('lấy được bảng phân bổ prompt', 'loi' not in report, str(report.get('loi', '')))

if 'loi' not in report:
    total_chars = report['tong_ky_tu']
    kernel_chars = report['nhan_ky_tu']
    print(
        f'      {kernel_chars:>7,}  {percent(kernel_chars, total_chars):>5.1f}%  NHÂN PROMPT (CLAUDE.md)'
    )
    for block in report['khoi']:
        print(f'      {block["ky_tu"]:>7,}  {block["phan_tram"]:>5}%  {block["ten"][:58]}')

    within_limit(
        f'cả prompt cố định không vượt {PROMPT_TOTAL_MAX_CHARS:,} ký tự',
        total_chars,
        PROMPT_TOTAL_MAX_CHARS,
        f'[hiện {total_chars:,} ký tự ~{report["tong_token_uoc"]:,} token, '
        f'còn {PROMPT_TOTAL_MAX_CHARS - total_chars:,} ký tự]',
    )
    # The measurement checks itself: a new block with an unusual heading would be folded into
    # its neighbour without a trace, and only the sum disagreeing exposes it.
    block_sum = kernel_chars + sum(block['ky_tu'] for block in report['khoi'])
    check(
        'các dòng của bảng cộng lại khớp tổng (không sót khối nào)',
        block_sum == total_chars,
        f'[cộng {block_sum:,} vs tổng {total_chars:,}]',
    )
    # The kernel row should be CLAUDE.md plus at most the joining newline. A larger gap means
    # the heading split put the end of the kernel in the wrong place.
    check(
        'dòng nhân của bảng chính là CLAUDE.md',
        abs(kernel_chars - kernel_size) <= 4,
        f'[bảng {kernel_chars:,} vs file {kernel_size:,}]',
    )

# --- 2. CORE_CONTRACT, which replaces CLAUDE.md on the compiled path -------------------------
# The key limit of this file. With context_sources on, CORE_CONTRACT takes the place of
# CLAUDE.md, and it is what lets models with a tight TPM work. A bloated contract would make
# the compiled path pointless.
CORE_CONTRACT_MAX_CHARS = 2_000

import context_compiler  # noqa: E402

contract = context_compiler.CORE_CONTRACT
within_limit(
    f'CORE_CONTRACT không vượt {CORE_CONTRACT_MAX_CHARS:,} ký tự',
    len(contract),
    CORE_CONTRACT_MAX_CHARS,
    f'[hiện {len(contract):,} ký tự ~{approx_tokens(len(contract)):,} token]',
)

# A ratio as well, so the rule still bites if CLAUDE.md gets slimmer later: the compiled path
# must stay much smaller than the legacy one, or switching the canary on would save nothing.
size_ratio = len(contract) / max(1, kernel_size)
within_limit(
    'đường biên dịch nhẹ hơn đường cũ từ 10 lần trở lên',
    size_ratio,
    0.10,
    f'[CORE_CONTRACT bằng {size_ratio * 100:.1f}% CLAUDE.md, '
    f'tiết kiệm {(1 - size_ratio) * 100:.0f}%]',
)

# --- 3. Tool schemas shown up front once the lazy layer applies -------------------------------
# Without the lazy layer every request carried 26 tools, roughly 17,000 characters. This limit
# stops the core group from growing back, either through new CORE_TOOL_FNS entries or through
# a core tool description that grows with the number of things a user connects.
CORE_TOOLS_MAX_CHARS = 3_000

import mcp_hub  # noqa: E402
import config  # noqa: E402


def make_vault_with_skills(count=30):
    """Build a vault holding `count` skills with long descriptions, as a real brain would."""
    vault = tempfile.mkdtemp(prefix='naota-budget-vault-')
    skills_root = os.path.join(vault, 'skills')
    os.makedirs(skills_root, exist_ok=True)
    long_text = 'mô tả skill dài để giống thật ' * 4
    for index in range(count):
        folder = os.path.join(skills_root, f'skill-{index:02d}')
        os.makedirs(folder, exist_ok=True)
        front_matter = f'---\nname: skill {index:02d}\ndescription: {long_text}\ngroup: Test\n---\n'
        with open(os.path.join(folder, 'SKILL.md'), 'w', encoding='utf-8') as handle:
            handle.write(front_matter + 'nội dung\n')
    return vault


every_tool, tool_routes = mcp_hub._builtin_tools('full', make_vault_with_skills())
eager_chars = json_size(every_tool)

config.read_settings = lambda: {'mcp': {'lazy_tools': True}}  # type: ignore[assignment]
shown_tools, _ = mcp_hub._apply_lazy(every_tool, tool_routes)
lazy_chars = json_size(shown_tools)

within_limit(
    f'schema tool gửi ngay không vượt {CORE_TOOLS_MAX_CHARS:,} ký tự',
    lazy_chars,
    CORE_TOOLS_MAX_CHARS,
    f'[hiện {lazy_chars:,} ký tự ~{approx_tokens(lazy_chars):,} token, {len(shown_tools)} tool]',
)
check(
    'tầng lazy cắt được phần lớn lên theo số skill',
    lazy_chars < eager_chars,
    f'[{eager_chars:,} → {lazy_chars:,} ký tự, '
    f'giảm {(1 - lazy_chars / max(1, eager_chars)) * 100:.0f}%]',
)

# --- 4. The compiled path's fixed cost fits the strictest model -------------------------------
# What all of this is for: the fixed blocks of the compiled path together must stay far below
# Groq's free limit, leaving space for the question, the history and the reply.
GROQ_FREE_TPM = 12_000
COMPILED_FIXED_MAX_TOKENS = 3_000  # so more than 9,000 tokens remain for the conversation

fixed_tokens = approx_tokens(len(contract) + lazy_chars)
within_limit(
    f'phần cố định của đường biên dịch không vượt {COMPILED_FIXED_MAX_TOKENS:,} token',
    fixed_tokens,
    COMPILED_FIXED_MAX_TOKENS,
    f'[hiện ~{fixed_tokens:,} token, còn ~{GROQ_FREE_TPM - fixed_tokens:,} '
    f'token so với hạn mức Groq miễn phí {GROQ_FREE_TPM:,} TPM]',
)

print()
if failed_labels:
    print(f'THẤT BẠI {len(failed_labels)}: {failed_labels}')
    sys.exit(1)
print('OK - test_prompt_budget: tất cả pass')
