"""CI must SAY which test is red, and timing checks must not measure the machine's speed.

    python tests/run.py ci_noi_ro_test_do      (offline)

Two lessons from the same red CI run.

**One: the log did not say which test failed.** CI did not run `tests/run.py`
(which prints a summary at the end) but its own bash loop, printing each file
name BEFORE running it and carrying on past failures. The red test's name ended
up buried among thousands of lines in the MIDDLE of the log, while the tail, the
only part readable once the log is truncated, showed the last test, which was
always green. So CI was known to be red with no clue where, and the whole log had
to be downloaded to find out. The loop now collects the names, prints them at the
END and pushes them to the GitHub summary.

**Two: some timing checks were measuring MACHINE SPEED.** The same commit ran
twice side by side: the `push` run was green, the `pull_request` run red. The
red run's Python test step took 4 minutes against 3 for the green one; that
machine was clearly slower that day. Hand-written limits such as `< 0.05` or
`< 0.3` seconds cannot tell "wrong code" from "slow machine", so they fail for
no reason and wear down trust in CI, which costs far more than what they guard.

The fix applied, and the rule for anyone writing tests later: **derive the limit
from the very constant the check is about** (the simulated slow CLI time, the
kill grace period, how long a source hangs), or **compare against a baseline
measured on the same machine**. Never hand-write a millisecond figure.
`test_khoi_dong_nhe.py` once measured a RATIO against `import fastapi`; now it
drops the clock altogether and lists the outside packages `import main` loads,
which is better still when the goal allows it.

This test pins both, since both are the kind of thing that gets quietly trimmed
during a clean-up.
"""

from _paths import ROOT  # noqa: E402,F401
import re

CI_YML = (ROOT / '.github' / 'workflows' / 'ci.yml').read_text(encoding='utf-8')
TESTS = ROOT / 'tests' / 'python'

_failed_names = []


def check(name, condition, detail='') -> None:
    note = ('  [' + str(detail) + ']') if detail and not condition else ''
    print(('ok   ' if condition else 'FAIL ') + name + note)
    if not condition:
        _failed_names.append(name)


def read_test(file_name):
    return (TESTS / file_name).read_text(encoding='utf-8')


def first_group(pattern, text):
    found = re.search(pattern, text)
    return found.group(1) if found else ''


# Part 1: CI collects the names of red tests and prints them at the END.
# Both steps (JS and Python) need it, not just one: the red run was in the Python
# step, but the JS step has a loop of exactly the same shape and so the same gap.
# The Python step now runs through tests/run.py (2 machines, 4 files at a time),
# so the four properties below are pinned in run.py rather than in a bash loop;
# the JS step is still a bash loop.
for label, _runner in (('JS', 'node'),):
    step = re.search(r'- name: Chạy test ' + label + r'[\s\S]*?exit \$status', CI_YML)
    step = step.group(0) if step else ''
    check(
        f'bước test {label}: có gom tên file đỏ lại',
        'dsdo="$dsdo $(basename "$f")"' in step,
        step[:120],
    )
    check(
        f'bước test {label}: in danh sách đỏ ở CUỐI bước',
        f'echo "ĐỎ (test {label}):$dsdo"' in step,
    )
    check(
        f'bước test {label}: đẩy luôn lên tóm tắt của GitHub (thấy ngay trên trang Actions)',
        '$GITHUB_STEP_SUMMARY' in step,
    )
    check(f'bước test {label}: vẫn thoát với mã lỗi', 'exit $status' in step)
    check(
        f'bước test {label}: vẫn chạy hết mọi file chứ không dừng ở file đỏ đầu tiên',
        'status=1' in step and 'break' not in step,
    )

RUN_PY = (ROOT / 'tests' / 'run.py').read_text(encoding='utf-8')
python_command = first_group(r'- name: Chạy test Python[\s\S]*?run: (.*)', CI_YML)
check(
    'bước test Python: chạy qua tests/run.py, có chia nhóm',
    'tests/run.py' in python_command and '--shard' in python_command,
    python_command,
)
check('bước test Python: không có ống nào nuốt mã thoát', '|' not in python_command, python_command)
check('run.py: gom tên file đỏ lại', 'do.append(ten)' in RUN_PY)
check('run.py: in danh sách đỏ ở CUỐI', 'ra("ĐỎ: " + ", ".join(do))' in RUN_PY)
check(
    'run.py: đẩy tên file đỏ lên tóm tắt của GitHub',
    'GITHUB_STEP_SUMMARY' in RUN_PY and '- ĐỎ `{t}`' in RUN_PY,
)
check(
    'run.py: vẫn thoát với mã lỗi khi có file đỏ',
    re.search(r'if do:[\s\S]{0,200}?return 1', RUN_PY) is not None,
)
check(
    'run.py: vẫn chạy hết mọi file chứ không dừng ở file đỏ đầu tiên',
    'break' not in RUN_PY.split('def main', 1)[1],
)

# The summary job `test` (branch protection requires exactly this name). Without
# `if: always()` a red dependency makes it skipped, and GitHub treats a skipped
# check as PASSED, so a PR with red tests could still be merged.
summary_job = first_group(r'\n  test:\n([\s\S]*?)(?=\n  [\w-]+:\n)', CI_YML)
check('CANARY: job tổng hợp `test` còn tồn tại', bool(summary_job))
check(
    'CANARY: job `test` phụ thuộc mọi nhóm test',
    'python' in summary_job and 'chung' in summary_job,
    summary_job[:80],
)
check(
    'CANARY: job `test` có `if: always()`',
    re.search(r'^\s*if: always\(\)\s*$', summary_job, re.M) is not None,
)
check(
    'CANARY: job `test` chỉ xanh khi mọi job ra `success`',
    '"$KQ_PYTHON" = "success"' in summary_job
    and '"$KQ_CHUNG" = "success"' in summary_job
    and 'exit 1' in summary_job,
)

# `do` is a bash KEYWORD. A variable named `do` is read differently depending on
# where it appears, and that kind of bug only shows up when CI actually runs,
# never when reading the file.
check(
    'CANARY: không dùng `do` làm tên biến (từ khoá của bash)',
    not re.search(r'^\s*do=', CI_YML, re.M),
)

check(
    'lý do vì sao phải in ở cuối được ghi ngay trong file',
    'phần đuôi' in CI_YML or 'cắt' in CI_YML,
)


# Part 2: timing checks are tied to constants, not hand-written milliseconds.
# Every entry below is a place that once hard-coded a number and was fixed. The
# constant's name is pinned because the fix is easily "tidied" back into a bare
# number.
# (test file, constants that must still be used, hand-written limits that must
# not return, why)
TIMING_ANCHORS = [
    (
        'test_khoi_dong_cham.py',
        ['CHAM_S', 'TUAN_TU_S', 'TRAN_S', 'TREO_S'],
        [r'mat *< *1\.0', r'mat2 *< *1\.5'],
        'trần suy từ số nguồn và thời gian mỗi nguồn',
    ),
    (
        'test_settings_khong_treo_theo_cli.py',
        ['SLOW_CLI_SECONDS'],
        [r'(mat|waited) *< *0\.3'],
        'trần suy từ chính thời gian CLI giả lập',
    ),
    (
        'test_dua_token_claude.py',
        ['loop_overhead'],
        [r'time\.time\(\) *- *t0 *< *0\.05'],
        'so với phép đo nền trên chính máy đó',
    ),
    (
        'test_terminal.py',
        ['INSTANT_LIMIT_S'],
        [r'(tre|took) *< *0\.5'],
        "một trần chung cho mọi phép đo 'trả về ngay'",
    ),
    (
        'test_claude_khong_tu_dang_xuat.py',
        ['GRACE_SECONDS'],
        [r'< *2\.5'],
        'trần buộc vào ân hạn thật của _kill_tree',
    ),
]
for file_name, required_constants, banned_limits, reason in TIMING_ANCHORS:
    source = read_test(file_name)
    for constant in required_constants:
        check(f'{file_name}: còn dùng {constant} ({reason})', constant in source)
    for banned in banned_limits:
        check(
            f'CANARY: {file_name} không quay lại ngưỡng chép tay /{banned}/',
            re.search(banned, source) is None,
        )

# A very tight limit is a sure sign of measuring machine speed: no real bug shows
# up only below 200ms and not at a wider margin, while a single GC pause or
# context switch on a CI machine is enough to cross it.
TIGHT_LIMIT = re.compile(r'(?:time\.time\(\)|perf_counter\(\))[^\n]*?-[^\n]*?<\s*0\.(?:0\d|1\d?)\b')
offending_lines = []
for path in sorted(TESTS.glob('test_*.py')):
    if path.name == 'test_ci_noi_ro_test_do.py':
        continue
    for line_number, line in enumerate(path.read_text(encoding='utf-8').split('\n'), 1):
        if TIGHT_LIMIT.search(line):
            offending_lines.append(f'{path.name}:{line_number}')
check(
    'CANARY: không test nào chốt thời gian trôi dưới 0.2s (đó là đo tốc độ máy)',
    not offending_lines,
    offending_lines[:5],
)

print()
if _failed_names:
    print(f'ĐỎ {len(_failed_names)} mục: ' + '; '.join(_failed_names[:4]))
    raise SystemExit(1)
print('Tất cả xanh.')
