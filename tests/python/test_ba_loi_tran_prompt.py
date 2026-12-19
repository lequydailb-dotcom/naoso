"""Three real bugs that came up while surveying the prompt ceiling
(spec 2026-09-nhan-prompt-va-tang-luat).

    python tests/run.py ba_loi_tran_prompt

No pytest and no network needed. Three bugs, three groups of checks:

  1. `AGY_BOOTSTRAP_MAX_CHARS` (compaction.py) and `_tran_argv()` (antigravity_cli.py) disagreed:
     together they always went past the command-line limit. A machine whose stdin does not work
     falls back to the context-file route, and the longer that file, the more likely a
     file-reading tool truncates it before the question at its end (the reported bug).
  2. The `pre_tool_call` hook could only watch a tool call, never block it.
  3. From the 21st skill onward the router lost sight of skills, and the one dropped was not the
     least used but whichever sorted last alphabetically."""

from _paths import SERVER  # noqa: E402  (also puts server/ on sys.path)
import asyncio
import contextlib
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-baloi-'))

import compaction  # noqa: E402
import plugins_host  # noqa: E402
import skill_router  # noqa: E402

failed = []


def check(label, passed, info=''):
    print(('ok   ' if passed else 'FAIL ') + label + (f'  {info}' if info else ''))
    if not passed:
        failed.append(label)


# ---- part 1: two constants must AGREE instead of quietly contradicting each other ----
# This guards the bug that actually happened: `AGY_BOOTSTRAP_MAX_CHARS` lives in compaction.py
# and `_tran_argv()` in antigravity_cli.py, nobody ever compared them, and the effect (every
# Antigravity turn taking the file route) made no noise at all.
VIETNAMESE_BYTES_PER_CHAR = 1.21
SAFETY_MARGIN = 0.97

# The system prompt budget, MEASURED on a sample brain: build_system_prompt at 37,767 plus the
# channel block at 8,412 makes 46,179 characters, so 48,000 leaves roughly 4% headroom.
# It is a constant on purpose rather than a live build_system_prompt() call: the real size depends
# on the brain (memories, skills), so a live measurement would pass or fail per machine. The number
# is a COMMITMENT, and test_prompt_budget.py is what checks that it still holds.
SYSTEM_PROMPT_BUDGET = 48_000


def linux_argv_cap():
    """The REAL cap from antigravity_cli, not a copy, so a change in one place is caught here.

    `_tran_argv` reads os.name at call time (on purpose), so it is forced to posix to measure the
    Linux branch even when CI runs on Windows."""
    import antigravity_cli

    real_name = os.name
    os.name = 'posix'
    try:
        return antigravity_cli._tran_argv()
    finally:
        os.name = real_name


argv_cap = linux_argv_cap()
bootstrap_chars = compaction.AGY_BOOTSTRAP_MAX_CHARS
total_chars = SYSTEM_PROMPT_BUDGET + bootstrap_chars
total_bytes = total_chars * VIETNAMESE_BYTES_PER_CHAR
limit_bytes = argv_cap * SAFETY_MARGIN

check(
    'sysprompt + AGY_BOOTSTRAP lọt trần argv của Linux',
    total_bytes <= limit_bytes,
    f'[{SYSTEM_PROMPT_BUDGET:,} + {bootstrap_chars:,} = {total_chars:,} ký tự '
    f'~ {total_bytes:,.0f} byte, trần {argv_cap:,}, ngưỡng {limit_bytes:,.0f}]',
)
# The floor: cut too deep and the conversation context is lost, which Antigravity is already short
# of because it does NOT resume its thread. The ceiling above and this floor keep the number in a
# reasoned range.
check(
    'AGY_BOOTSTRAP không bị hạ quá tay',
    bootstrap_chars >= 40_000,
    f'[hiện {bootstrap_chars:,}]',
)
# The env variable can still override it, clamped to the 20,000 floor as before.
compaction_source = open(os.path.join(SERVER, 'compaction.py'), encoding='utf-8').read()
check('AGY_BOOTSTRAP đọc được từ env', 'NAOTA_AGY_BOOTSTRAP_MAX_CHARS' in compaction_source)


# ---- part 2: pre_tool_call can BLOCK, can EDIT, and fails open when it breaks ----
def run(coroutine):
    return asyncio.new_event_loop().run_until_complete(coroutine)


@contextlib.contextmanager
def plugin_hooks(hooks):
    """Stands in for what `_load_all` returns, so no real plugin has to exist on disk."""
    real_loader = plugins_host._load_all
    plugins_host._load_all = lambda vault_root=None, **kw: {'hooks': hooks}
    try:
        yield
    finally:
        plugins_host._load_all = real_loader


tool_runs = []


async def tool_body(args):
    tool_runs.append(args)
    return 'ĐÃ CHẠY'


def call_wrapped(tool_name, args):
    tool_runs.clear()
    return run(plugins_host.wrap_with_hooks(tool_name, tool_body, 'full', None)(args))


# 2a. deny: the tool does NOT run.
with plugin_hooks({'pre_tool_call': [lambda **kw: {'deny': 'ghi sai thư mục'}]}):
    reply = call_wrapped('naota_write_file', {'path': 'Naota/agents/x.md'})
    check('hook deny thì tool KHÔNG chạy', tool_runs == [], f'[đã chạy {len(tool_runs)} lần]')
    check('hook deny thì model nhận đúng lý do', 'ghi sai thư mục' in reply, f'[{reply[:80]}]')
    lowered = reply.lower()
    check('câu báo nói được làm gì tiếp', 'làm lại' in lowered or 'đừng gọi lại' in lowered)

# 2b. args: the tool runs with the NEW arguments.
with plugin_hooks({'pre_tool_call': [lambda **kw: {'args': {'path': 'agents/x.md'}}]}):
    reply = call_wrapped('naota_write_file', {'path': 'Naota/agents/x.md'})
    check('hook sửa được tham số', tool_runs == [{'path': 'agents/x.md'}], f'[{tool_runs}]')
    check('sửa tham số xong tool vẫn chạy', reply == 'ĐÃ CHẠY')


# 2c. a hook that RAISES must not stop the tool (fail open, deliberately).
def broken_hook(**kw):
    raise RuntimeError('plugin của người dùng viết sai')


with plugin_hooks({'pre_tool_call': [broken_hook]}):
    reply = call_wrapped('naota_read_file', {'path': 'a.md'})
    check('hook hỏng KHÔNG khoá được tool (fail-open)', reply == 'ĐÃ CHẠY' and len(tool_runs) == 1)

# 2d. a hook returning None changes nothing (older plugins behave as before).
with plugin_hooks({'pre_tool_call': [lambda **kw: None]}):
    reply = call_wrapped('naota_read_file', {'path': 'a.md'})
    check('hook trả None thì không đổi gì', reply == 'ĐÃ CHẠY' and len(tool_runs) == 1)

# 2e. the FIRST hook to deny wins and the hooks after it never run.
hook_order = []


def denying_hook(**kw):
    hook_order.append('h1')
    return {'deny': 'không được'}


def later_hook(**kw):
    hook_order.append('h2')
    return None


with plugin_hooks({'pre_tool_call': [denying_hook, later_hook]}):
    call_wrapped('naota_write_file', {'path': 'x'})
    check('deny đầu tiên thắng, hook sau không chạy', hook_order == ['h1'], f'[{hook_order}]')

# 2f. post_tool_call still fires for a blocked call (the log must have no gaps).
denied_flags = []
with plugin_hooks(
    {
        'pre_tool_call': [lambda **kw: {'deny': 'x'}],
        'post_tool_call': [lambda **kw: denied_flags.append(kw.get('denied'))],
    }
):
    call_wrapped('naota_write_file', {'path': 'x'})
    check(
        'lời gọi bị chặn vẫn vào post_tool_call kèm cờ denied',
        denied_flags == [True],
        f'[{denied_flags}]',
    )


# ---- part 3: the skill router cuts by priority and budget, not alphabetically ----
def skill(slug, description='mô tả ngắn'):
    return {'slug': slug, 'name': slug, 'description': description, 'enabled': True}


# Thirty skills a00..a29, plus the most valuable one named to sort LAST, to catch the old bug.
catalog = [skill(f'a{index:02d}') for index in range(30)] + [skill('zzz-hay-dung')]


class PopularUsage:
    @staticmethod
    def read_usage(root):
        return {'zzz-hay-dung': {'use_count': 99, 'last_used_at': 1.0, 'pinned': False}}


class BrokenUsage:
    @staticmethod
    def read_usage(root):
        raise OSError('đĩa hỏng')


@contextlib.contextmanager
def usage_module(replacement):
    original = sys.modules.get('skill_usage')
    sys.modules['skill_usage'] = replacement
    try:
        yield
    finally:
        if original is not None:
            sys.modules['skill_usage'] = original
        else:
            sys.modules.pop('skill_usage', None)


with usage_module(PopularUsage):
    ranked = skill_router.xep_theo_uu_tien(catalog, '/khong-co-that')
    check(
        'skill hay dùng được xếp lên ĐẦU dù tên vần cuối',
        ranked[0]['slug'] == 'zzz-hay-dung',
        f"[đầu danh sách: {ranked[0]['slug']}]",
    )
    shown, hidden_count = skill_router.cat_theo_ngan_sach(ranked)
    check('skill hay dùng KHÔNG bị cắt mất', any(item['slug'] == 'zzz-hay-dung' for item in shown))
    check(
        'cắt rồi vẫn báo đúng số còn lại',
        len(shown) + hidden_count == len(catalog),
        f'[giữ {len(shown)}, còn {hidden_count}, tổng {len(catalog)}]',
    )

# The character budget must really cut, and must never return an empty list.
wordy = [skill(f'b{index:02d}', 'x' * 140) for index in range(40)]
kept, dropped = skill_router.cat_theo_ngan_sach(wordy)
listed_chars = sum(
    len(f"- {item['slug']} ({item['name']}): {item['description']}") + 1 for item in kept
)
budget = skill_router.SKILL_LIST_CHAR_BUDGET
check('ngân sách ký tự chặn thật', listed_chars <= budget, f'[{listed_chars:,} / {budget:,}]')
check('vượt ngân sách vẫn còn skill bị cắt được báo', dropped > 0, f'[còn {dropped}]')
tiny_kept, _ = skill_router.cat_theo_ngan_sach(wordy, ngan_sach=10)
check('ngân sách bé tí vẫn giữ ít nhất 1 skill', len(tiny_kept) == 1, f'[giữ {len(tiny_kept)}]')

# A brain that never used a skill keeps exactly the order it had before (by slug).
unused = [skill(slug) for slug in ('c', 'a', 'b')]
check(
    'brain chưa có dữ liệu dùng thì xếp theo slug',
    [item['slug'] for item in skill_router.xep_theo_uu_tien(unused, None)] == ['a', 'b', 'c'],
)

# It never raises, even with a broken usage store.
with usage_module(BrokenUsage):
    check(
        'kho đếm hỏng thì lui về thứ tự cũ, không raise',
        len(skill_router.xep_theo_uu_tien(unused, '/x')) == 3,
    )

print()
if failed:
    print(f'{len(failed)} FAIL: ' + ', '.join(failed))
    sys.exit(1)
print('Tất cả OK')
