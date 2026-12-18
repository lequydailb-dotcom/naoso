"""Three real bugs found while surveying the prompt ceiling (spec 2026-09-nhan-prompt-va-tang-luat).

    python tests/run.py ba_loi_tran_prompt

Needs no pytest and no network. Three bugs, three groups of checks:

  1. `AGY_BOOTSTRAP_MAX_CHARS` (compaction.py) and `_tran_argv()` (antigravity_cli.py) contradicted
     each other: added up they always exceeded the command-line limit. A machine where stdin does
     not work falls back to the context-file route, and the longer that file, the likelier a
     file-reading tool cuts it before reaching the question at the end (the reported bug).
  2. The `pre_tool_call` hook could only observe, never block a tool call.
  3. From the 21st skill on, the router could not see skills, and what was cut was not the least
     used one but the last in alphabetical order."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-baloi-'))

import compaction  # noqa: E402
import plugins_host  # noqa: E402
import skill_router  # noqa: E402

_failures = []


def record(label, passed, info=''):
    print(('ok   ' if passed else 'FAIL ') + label + (('  ' + info) if info else ''))
    if not passed:
        _failures.append(label)


# Part 1: two constants must AGREE with each other and not contradict silently. This guards the exact
# bug that happened: `AGY_BOOTSTRAP_MAX_CHARS` lives in compaction.py and `_tran_argv()` in
# antigravity_cli.py, nobody put them side by side, and the effect (every Antigravity turn taking the
# file route) was completely silent.
BYTE_TREN_KY_TU_VI = 1.21
BIEN_AN_TOAN = 0.97


# Budget for the system prompt. MEASURED on a sample brain: build_system_prompt 37,767 plus the
# channel block 8,412 gives 46,179 characters, so 48,000 leaves about 4% margin.
# It is declared as a constant on purpose instead of calling build_system_prompt() at test time: the
# real size depends on the brain (memories, skills), so measuring live would make the test red or green
# by machine. The number is a COMMITMENT, and test_prompt_budget.py is what checks it still holds.
SYSPROMPT_NGAN_SACH = 48_000


# Reads the REAL cap from antigravity_cli instead of copying the number, so changing it in one place
# is caught here. `_tran_argv` reads os.name when called (on purpose), so it is forced to posix to
# measure the Linux branch even when CI runs on Windows.
def _tran_argv_linux():
    import antigravity_cli

    saved_name = os.name
    try:
        os.name = 'posix'
        return antigravity_cli._tran_argv()
    finally:
        os.name = saved_name


_cap = _tran_argv_linux()
_tong_ky_tu = SYSPROMPT_NGAN_SACH + compaction.AGY_BOOTSTRAP_MAX_CHARS
_tong_byte = _tong_ky_tu * BYTE_TREN_KY_TU_VI

record(
    'sysprompt + AGY_BOOTSTRAP lọt trần argv của Linux',
    _tong_byte <= _cap * BIEN_AN_TOAN,
    f'[{SYSPROMPT_NGAN_SACH:,} + {compaction.AGY_BOOTSTRAP_MAX_CHARS:,} = {_tong_ky_tu:,} ký tự '
    f'~ {_tong_byte:,.0f} byte, trần {_cap:,}, ngưỡng {_cap * BIEN_AN_TOAN:,.0f}]',
)


# Floor: cutting it too far loses the conversation context, which Antigravity already lacks because
# it does NOT resume the thread. The ceiling above and this floor pin the number to a reasoned range.
record(
    'AGY_BOOTSTRAP không bị hạ quá tay',
    compaction.AGY_BOOTSTRAP_MAX_CHARS >= 40_000,
    f'[hiện {compaction.AGY_BOOTSTRAP_MAX_CHARS:,}]',
)


# The env variable can still override it, and it is still clamped to the 20,000 floor as before.
record(
    'AGY_BOOTSTRAP đọc được từ env',
    'NAOTA_AGY_BOOTSTRAP_MAX_CHARS'
    in open(os.path.join(SERVER, 'compaction.py'), encoding='utf-8').read(),
)


# Part 2: the pre_tool_call hook must be able to BLOCK, EDIT, and fail open when it breaks.
def _run_coro(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class _Ctx:
    def __init__(self, hooks):
        self.hooks = hooks


# Replaces what `_load_all` returns, so no real plugin has to be built on disk. Returns an undo function.
def _patch_hooks(hooks):
    original_loader = plugins_host._load_all
    plugins_host._load_all = lambda vault_root=None, **kw: {'hooks': hooks}
    return lambda: setattr(plugins_host, '_load_all', original_loader)


_ran = []


async def _inner(args):
    _ran.append(args)
    return 'ĐÃ CHẠY'


# 2a. deny: the tool does NOT run.
_restore = _patch_hooks({'pre_tool_call': [lambda **kw: {'deny': 'ghi sai thư mục'}]})
try:
    _ran.clear()
    wrapped = plugins_host.wrap_with_hooks('naota_write_file', _inner, 'full', None)
    result = _run_coro(wrapped({'path': 'Naota/agents/x.md'}))
    record('hook deny thì tool KHÔNG chạy', _ran == [], f'[đã chạy {len(_ran)} lần]')
    record('hook deny thì model nhận đúng lý do', 'ghi sai thư mục' in result, f'[{result[:80]}]')
    record(
        'câu báo nói được làm gì tiếp',
        'làm lại' in result.lower() or 'đừng gọi lại' in result.lower(),
    )
finally:
    _restore()

# 2b. args: the tool runs with the NEW arguments.

_restore = _patch_hooks({'pre_tool_call': [lambda **kw: {'args': {'path': 'agents/x.md'}}]})
try:
    _ran.clear()
    wrapped = plugins_host.wrap_with_hooks('naota_write_file', _inner, 'full', None)
    result = _run_coro(wrapped({'path': 'Naota/agents/x.md'}))
    record('hook sửa được tham số', _ran == [{'path': 'agents/x.md'}], f'[{_ran}]')
    record('sửa tham số xong tool vẫn chạy', result == 'ĐÃ CHẠY')
finally:
    _restore()


# 2c. a hook that RAISES must not stop the tool (fail open, on purpose).
def _hong(**kw):
    raise RuntimeError('plugin của người dùng viết sai')


_restore = _patch_hooks({'pre_tool_call': [_hong]})
try:
    _ran.clear()
    wrapped = plugins_host.wrap_with_hooks('naota_read_file', _inner, 'full', None)
    result = _run_coro(wrapped({'path': 'a.md'}))
    record('hook hỏng KHÔNG khoá được tool (fail-open)', result == 'ĐÃ CHẠY' and len(_ran) == 1)
finally:
    _restore()


# 2d. a hook returning None changes nothing (old plugins keep their behaviour).
_restore = _patch_hooks({'pre_tool_call': [lambda **kw: None]})
try:
    _ran.clear()
    wrapped = plugins_host.wrap_with_hooks('naota_read_file', _inner, 'full', None)
    result = _run_coro(wrapped({'path': 'a.md'}))
    record('hook trả None thì không đổi gì', result == 'ĐÃ CHẠY' and len(_ran) == 1)
finally:
    _restore()


# 2e. the FIRST hook that says deny wins, and later hooks do not run.
_called = []


def _h1(**kw):
    _called.append('h1')
    return {'deny': 'không được'}


def _hook_b(**kw):
    _called.append('h2')
    return None


_restore = _patch_hooks({'pre_tool_call': [_h1, _hook_b]})
try:
    _ran.clear()
    wrapped = plugins_host.wrap_with_hooks('naota_write_file', _inner, 'full', None)
    _run_coro(wrapped({'path': 'x'}))
    record('deny đầu tiên thắng, hook sau không chạy', _called == ['h1'], f'[{_called}]')
finally:
    _restore()


# 2f. post_tool_call still fires when the call was blocked (the log must have no holes).
_swapped = []
_restore = _patch_hooks(
    {
        'pre_tool_call': [lambda **kw: {'deny': 'x'}],
        'post_tool_call': [lambda **kw: _swapped.append(kw.get('denied'))],
    }
)
try:
    wrapped = plugins_host.wrap_with_hooks('naota_write_file', _inner, 'full', None)
    _run_coro(wrapped({'path': 'x'}))
    record(
        'lời gọi bị chặn vẫn vào post_tool_call kèm cờ denied', _swapped == [True], f'[{_swapped}]'
    )
finally:
    _restore()


# Part 3: the skill router cuts by priority and budget, not alphabetically.
# 30 skills named a00..a29; the one worth the most is named to sort LAST, to catch the old bug.
def _make_skill(slug, desc='mô tả ngắn'):
    return {'slug': slug, 'name': slug, 'description': desc, 'enabled': True}


_meta_list = [_make_skill(f'a{i:02d}') for i in range(30)]
_meta_list.append(_make_skill('zzz-hay-dung'))


class _UsageGia:
    @staticmethod
    def read_usage(root):
        return {'zzz-hay-dung': {'use_count': 99, 'last_used_at': 1.0, 'pinned': False}}


_orig_usage = sys.modules.get('skill_usage')
sys.modules['skill_usage'] = _UsageGia
try:
    _sorted = skill_router.xep_theo_uu_tien(_meta_list, '/khong-co-that')
    record(
        'skill hay dùng được xếp lên ĐẦU dù tên vần cuối',
        _sorted[0]['slug'] == 'zzz-hay-dung',
        f"[đầu danh sách: {_sorted[0]['slug']}]",
    )

    _visible, _hidden = skill_router.cat_theo_ngan_sach(_sorted)
    record('skill hay dùng KHÔNG bị cắt mất', any(s['slug'] == 'zzz-hay-dung' for s in _visible))
    record(
        'cắt rồi vẫn báo đúng số còn lại',
        len(_visible) + _hidden == len(_meta_list),
        f'[giữ {len(_visible)}, còn {_hidden}, tổng {len(_meta_list)}]',
    )
finally:
    if _orig_usage is not None:
        sys.modules['skill_usage'] = _orig_usage
    else:
        sys.modules.pop('skill_usage', None)


# The character budget must really cut, and must never return an empty list.
_dai = [_make_skill(f'b{i:02d}', 'x' * 140) for i in range(40)]
_kept_list, _cut_count = skill_router.cat_theo_ngan_sach(_dai)
_tong = sum(len(f"- {s['slug']} ({s['name']}): {s['description']}") + 1 for s in _kept_list)
record(
    'ngân sách ký tự chặn thật',
    _tong <= skill_router.SKILL_LIST_CHAR_BUDGET,
    f'[{_tong:,} / {skill_router.SKILL_LIST_CHAR_BUDGET:,}]',
)
record('vượt ngân sách vẫn còn skill bị cắt được báo', _cut_count > 0, f'[còn {_cut_count}]')

_tiny_list, _tiny_cut = skill_router.cat_theo_ngan_sach(_dai, ngan_sach=10)
record('ngân sách bé tí vẫn giữ ít nhất 1 skill', len(_tiny_list) == 1, f'[giữ {len(_tiny_list)}]')


# A brain that never used a skill: the order must be exactly what it was before this change (by slug).
_rarely_used = [_make_skill(s) for s in ('c', 'a', 'b')]
record(
    'brain chưa có dữ liệu dùng thì xếp theo slug',
    [s['slug'] for s in skill_router.xep_theo_uu_tien(_rarely_used, None)] == ['a', 'b', 'c'],
)


# Never raises, even when the usage store is broken.
class _UsageHong:
    @staticmethod
    def read_usage(root):
        raise OSError('đĩa hỏng')


sys.modules['skill_usage'] = _UsageHong
try:
    record(
        'kho đếm hỏng thì lui về thứ tự cũ, không raise',
        len(skill_router.xep_theo_uu_tien(_rarely_used, '/x')) == 3,
    )
finally:
    if _orig_usage is not None:
        sys.modules['skill_usage'] = _orig_usage
    else:
        sys.modules.pop('skill_usage', None)


print()
if _failures:
    print(f'{len(_failures)} FAIL: ' + ', '.join(_failures))
    sys.exit(1)
print('Tất cả OK')
