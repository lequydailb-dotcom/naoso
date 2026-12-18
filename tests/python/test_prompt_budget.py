"""Budget guard for the fixed blocks that ride along with every chat turn.

    python tests/run.py prompt_budget

Why it exists: `CLAUDE.md` grew from 21,479 to 26,505 characters (+23%) during the very
weeks the adaptive runtime was being built to stop prompt growth, and nobody noticed because
nothing was watching. Every character added to these blocks is a tax on every turn of every
model.

The caps are grounded in arithmetic, not taste: Groq's free on_demand tier allows 12,000
tokens per minute for `llama-3.3-70b-versatile`, and one Naota turn once sent 21,446 tokens,
so it was rejected before it could answer. That is the problem this whole line of work set
out to solve.

Three caps, three different jobs:
  1. `CLAUDE.md` - stop drift on the legacy path that runs today.
  2. `CORE_CONTRACT` - protect what the compiled path achieved (it is what makes Groq usable).
  3. Core tool schemas - protect what the lazy tool layer achieved.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import json
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-budget-'))

_failures = []


def check(label, passed, note=''):
    print(('ok   ' if passed else 'FAIL ') + label + (('  ' + note) if note else ''))
    if not passed:
        _failures.append(label)


def approx_tokens(chars):
    """Rough token estimate for mixed Vietnamese and English; good enough to police a cap."""
    return int(chars / 3.5)


def json_size(items):
    return sum(len(json.dumps(item, ensure_ascii=False)) for item in items)


# ============================================================
# 1. CLAUDE.md, the system prompt of the legacy path
# ============================================================
# This cap is FROZEN. It used to be a number one could raise "with good reason", next to a
# note saying the next time it is hit, cut content instead of raising it. That note was
# ignored three times in a row (21,479 -> 26,505 -> 30,016 -> 33,600). Nobody acted in bad
# faith; editing one number to turn the test green is simply easier than trimming text.
# A comment is not a barrier.
#
# The real barrier is that this value must EQUAL `main.PROMPT_KERNEL_MAX_CHARS`, checked
# just below. Raising the cap means editing two files and justifying it in both: enough
# friction to make the editor stop and think.
#
# When the cap is hit, move a section OUT of the prompt instead of raising the number:
# - material only a Claude Code session editing this repo needs goes to `docs/` (that is
#   how "Dev conventions" left, keeping a one-line pointer and saving over 1,000 chars);
# - know-how used occasionally rather than every turn goes into a skill under `skills/`,
#   which the router loads only when it is actually called.
# Both keep the capability and only change where it lives.
#
# Measurement notes. With `cl100k_base`, 33,369 characters came to 6,555 tokens (5.09 chars
# per token): the English text has more characters yet fewer tokens than the older
# Vietnamese one (about 8,576 by this file's own ratio, 30,016 / 3.5). `approx_tokens()`
# is tuned for Vietnamese, so it overstates English by roughly 45%; do not split it into
# per-language ratios, because it also measures the other sources here and they would no
# longer be comparable. `cl100k_base` is OpenAI's tokenizer, not Claude's, so it is only
# good for comparing two versions with the same ruler. To re-measure:
#     python -m pip install tiktoken
#     python -c "import tiktoken; print(len(tiktoken.get_encoding('cl100k_base').encode(
#         open('CLAUDE.md', encoding='utf-8').read())))"
# The cap was lowered to 29,200 after four on-demand sections were condensed into pointers
# to the naota-builder skill (CLAUDE.md 33,591 -> 28,599 chars, measured 12,361 -> about
# 10,500 Claude tokens).
KERNEL_MAX_CHARS = 29_200

claude_md = (ROOT / 'CLAUDE.md').read_text(encoding='utf-8')
check(
    f'CLAUDE.md dưới trần {KERNEL_MAX_CHARS:,} ký tự',
    len(claude_md) <= KERNEL_MAX_CHARS,
    f'[hiện {len(claude_md):,} ký tự ~{approx_tokens(len(claude_md)):,} token, '
    f'còn {KERNEL_MAX_CHARS - len(claude_md):,} ký tự]',
)

# "Dev conventions" was moved out of the prompt (it only serves sessions editing this repo,
# never a Naota user), leaving a pointer in CLAUDE.md. These two canaries keep that pointer
# honest: deleting or renaming the target without updating CLAUDE.md turns them red.
DEV_CONVENTIONS = ROOT / 'docs' / 'quy-uoc-dev.md'
check('CLAUDE.md còn trỏ sang file quy ước dev', 'docs/quy-uoc-dev.md' in claude_md)
check(
    'file quy ước dev có thật và còn luật đặt xí chỗ số phiên bản',
    DEV_CONVENTIONS.exists() and 'xí chỗ' in DEV_CONVENTIONS.read_text(encoding='utf-8'),
)

# ------------------------------------------------------------
# 1b. The cap is frozen, and the real total is measured
# ------------------------------------------------------------
import main  # noqa: E402

check(
    'trần trong code và trần trong test vẫn khớp nhau',
    main.PROMPT_KERNEL_MAX_CHARS == KERNEL_MAX_CHARS,
    f'[main.PROMPT_KERNEL_MAX_CHARS={main.PROMPT_KERNEL_MAX_CHARS:,}, '
    f'test KERNEL_MAX_CHARS={KERNEL_MAX_CHARS:,}]',
)

# More important than the kernel cap: the TOTAL fixed characters sent with each turn. The
# kernel is only one of about seven blocks joined into the system prompt, and it used to be
# the only one anybody watched, so CLAUDE.md was trimmed by hundreds of characters while the
# channel block quietly took over 7,000. `do_phan_bo_prompt` assembles the real prompt and
# counts it, so these numbers are measured, not summed estimates.
PROMPT_TOTAL_MAX_CHARS = 50_000

breakdown = main.do_phan_bo_prompt('brain')
check('đo được bảng phân bổ prompt', 'loi' not in breakdown, str(breakdown.get('loi', '')))

if 'loi' not in breakdown:
    total_chars = breakdown['tong_ky_tu']
    kernel_chars = breakdown['nhan_ky_tu']
    print(
        f'      {kernel_chars:>7,}  '
        f'{kernel_chars * 100.0 / max(1, total_chars):>5.1f}%  '
        f'NHÂN PROMPT (CLAUDE.md)'
    )
    for block in breakdown['khoi']:
        print(f'      {block["ky_tu"]:>7,}  {block["phan_tram"]:>5}%  {block["ten"][:58]}')

    check(
        f'tổng prompt cố định dưới trần {PROMPT_TOTAL_MAX_CHARS:,} ký tự',
        total_chars <= PROMPT_TOTAL_MAX_CHARS,
        f'[hiện {total_chars:,} ký tự ~{breakdown["tong_token_uoc"]:,} token, '
        f'còn {PROMPT_TOTAL_MAX_CHARS - total_chars:,} ký tự]',
    )
    # Self-check of the measurement: a block added with an unexpected heading style would be
    # silently counted into its neighbour, and only a mismatch in the sum reveals that.
    summed = kernel_chars + sum(block['ky_tu'] for block in breakdown['khoi'])
    check(
        'bảng phân bổ cộng lại đúng bằng tổng (không khối nào rơi mất)',
        summed == total_chars,
        f'[cộng {summed:,} vs tổng {total_chars:,}]',
    )
    # The kernel row must be CLAUDE.md itself, give or take the newline joining the next
    # block. A bigger gap means the heading split misjudged where the kernel ends.
    check(
        "phần 'nhân' trong bảng đúng là CLAUDE.md",
        abs(kernel_chars - len(claude_md)) <= 4,
        f'[bảng {kernel_chars:,} vs file {len(claude_md):,}]',
    )

# ============================================================
# 2. CORE_CONTRACT, the compiled path's core prompt (replaces CLAUDE.md under the canary)
# ============================================================
# The most important cap in this file: CORE_CONTRACT stands in for CLAUDE.md when
# context_sources is on, and it is what lets TPM-limited models work at all. If it bloats,
# the compiled path loses its reason to exist.
CORE_CONTRACT_MAX_CHARS = 2_000

import context_compiler  # noqa: E402

core_contract = context_compiler.CORE_CONTRACT
check(
    f'CORE_CONTRACT dưới trần {CORE_CONTRACT_MAX_CHARS:,} ký tự',
    len(core_contract) <= CORE_CONTRACT_MAX_CHARS,
    f'[hiện {len(core_contract):,} ký tự ~{approx_tokens(len(core_contract)):,} token]',
)

# Also pin the RATIO, so the rule stays meaningful if CLAUDE.md is slimmed later: the
# compiled path must be far smaller than the legacy one or turning the canary on saves nothing.
contract_ratio = len(core_contract) / max(1, len(claude_md))
check(
    'đường biên dịch nhỏ hơn legacy ít nhất 10 lần',
    contract_ratio <= 0.10,
    f'[CORE_CONTRACT bằng {contract_ratio * 100:.1f}% CLAUDE.md, '
    f'tiết kiệm {(1 - contract_ratio) * 100:.0f}%]',
)

# ============================================================
# 3. Tool schemas shown up front, after the lazy layer
# ============================================================
# Before the lazy layer, 26 tools weighing about 17,000 characters went into every request.
# This cap keeps the core group from creeping back, whether by adding to CORE_TOOL_FNS or by
# a core tool's description growing with how many things the user plugs in.
CORE_TOOLS_MAX_CHARS = 3_000

import mcp_hub  # noqa: E402
import config  # noqa: E402


def make_vault_with_skills(count=30):
    """A vault with `count` skills carrying long descriptions, like a real brain does."""
    vault = tempfile.mkdtemp(prefix='naota-budget-vault-')
    os.makedirs(os.path.join(vault, 'skills'), exist_ok=True)
    description = 'mô tả skill dài để giống thật ' * 4
    for number in range(count):
        skill_dir = os.path.join(vault, 'skills', f'skill-{number:02d}')
        os.makedirs(skill_dir, exist_ok=True)
        with open(os.path.join(skill_dir, 'SKILL.md'), 'w', encoding='utf-8') as handle:
            handle.write(
                f'---\nname: skill {number:02d}\ndescription: '
                + description
                + '\ngroup: Test\n---\nnội dung\n'
            )
    return vault


all_tools, tool_routes = mcp_hub._builtin_tools('full', make_vault_with_skills())
eager_chars = json_size(all_tools)

config.read_settings = lambda: {'mcp': {'lazy_tools': True}}  # type: ignore[assignment]
lazy_tools, _ = mcp_hub._apply_lazy(all_tools, tool_routes)
lazy_chars = json_size(lazy_tools)

check(
    f'schema tool hiện thẳng dưới trần {CORE_TOOLS_MAX_CHARS:,} ký tự',
    lazy_chars <= CORE_TOOLS_MAX_CHARS,
    f'[hiện {lazy_chars:,} ký tự ~{approx_tokens(lazy_chars):,} token, {len(lazy_tools)} tool]',
)
check(
    'tầng lazy thật sự cắt được phần phình theo số skill',
    lazy_chars < eager_chars,
    f'[{eager_chars:,} → {lazy_chars:,} ký tự, '
    f'giảm {(1 - lazy_chars / max(1, eager_chars)) * 100:.0f}%]',
)

# ============================================================
# 4. The compiled path's fixed cost fits the tightest model
# ============================================================
# The point of the whole exercise: the compiled path's fixed blocks together must sit well
# under Groq's free-tier limit and still leave room for the question, history and answer.
GROQ_FREE_TPM = 12_000
COMPILED_FIXED_MAX_TOKENS = 3_000  # leaves over 9,000 tokens for the conversation itself

compiled_fixed_tokens = approx_tokens(len(core_contract) + lazy_chars)
check(
    f'chi phí cố định đường biên dịch dưới {COMPILED_FIXED_MAX_TOKENS:,} token',
    compiled_fixed_tokens <= COMPILED_FIXED_MAX_TOKENS,
    f'[hiện ~{compiled_fixed_tokens:,} token, còn ~{GROQ_FREE_TPM - compiled_fixed_tokens:,} '
    f'token dưới hạn mức Groq miễn phí {GROQ_FREE_TPM:,} TPM]',
)

print()
if _failures:
    print(f'THẤT BẠI {len(_failures)}: {_failures}')
    sys.exit(1)
print('OK - test_prompt_budget: tất cả pass')
