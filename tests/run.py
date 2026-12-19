"""Run every NAOTA test file, Python and JS, from any working folder.

Examples:
    python tests/run.py                  # the whole suite
    python tests/run.py zalo             # only files whose name contains 'zalo'
    python tests/run.py --js             # JS files only
    python tests/run.py --py             # Python files only
    python tests/run.py -v               # also show the tail of each failing file's output
    python tests/run.py --jobs 4         # four files at a time (default: one after another)
    python tests/run.py --py --shard 1/2 # run only group 1 of 2 (how CI splits the work)
    python tests/run.py --py --plan 2    # print the split into 2 groups and stop
    python tests/run.py --update-timings # store the measured durations in tests/test_timings.json
    python tests/run.py --timeout 1200   # a file still running after 1200 s is killed and counted red

The script exists so nobody has to retype a shell loop on Windows, and so the tests never run on
a system Python that lacks the project's libraries: it finds the project .venv by itself.

CI goes through here too, on several machines with several files at once. Every test file still
gets its own Python process and its own temp folder.
"""

import json
import os
import queue
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY_DIR = ROOT / 'tests' / 'python'
JS_DIR = ROOT / 'tests' / 'js'

# Seconds each file took last time. Only used to balance the groups: a stale or missing entry can
# make one group a few minutes longer, but never drops or repeats a test, because the file list
# always comes from scanning the folders.
TIMINGS = ROOT / 'tests' / 'test_timings.json'

# Files that MEASURE time (load ratios, limits derived from wait constants...). With several
# workers they run alone at the very end, since a busy CPU skews what they measure: one CI run
# went red in a startup-ratio test only because three other files were running beside it. The
# names come from the timing tests pinned in tests/python/test_ci_noi_ro_test_do.py. A name
# missing here loses no test, that file just shares the machine with the others.
# test_khoi_dong_nhe.py was taken off: it now lists what main imports instead of timing it.
CHAY_RIENG = frozenset(
    {
        'test_khoi_dong_cham.py',
        'test_settings_khong_treo_theo_cli.py',
        'test_dua_token_claude.py',
        'test_terminal.py',
        'test_claude_khong_tu_dang_xuat.py',
    }
)

# Most retries after a parallel run: more red files than this means real breakage, not noise.
_RERUN_LIMIT = 10
# Exit code given to a file that was killed for running past --timeout.
_TIMED_OUT = 124
# Options that take a value, either as `--jobs 4` or as `--jobs=4`.
_VALUED_OPTIONS = ('--jobs', '--shard', '--plan', '--timeout')

# Temp folders a test's leftover child process still held open: tried again before exiting.
_LEFTOVER_DIRS = []


def child_env(base=None) -> dict:
    """Environment handed to every test file: `base` (default: ours) without the live machine.

    In November 2026 NAOTA ran this suite inside its own container, whose environment pointed at
    the real settings.json and carried the admin password, and one test overwrote the owner's
    account. tests/python/_live_env.py strips those variables; see that file for the list.
    """
    sys.path.insert(0, str(PY_DIR))
    try:
        import _live_env
    finally:
        sys.path.remove(str(PY_DIR))
    env = _live_env.scrub(dict(os.environ if base is None else base))
    # No test may build a real judge, review, team or speech engine, including tests that never
    # import _paths.py. tests/python/test_t3_fix_judge_guard.py looks for these exact spellings.
    env.update(
        PYTHONIOENCODING='utf-8',
        NAOTA_NO_REAL_JUDGE_ENGINE="1",
        NAOTA_NO_REAL_REVIEW_ENGINE="1",
        NAOTA_NO_REAL_TEAM_ENGINE='1',
        NAOTA_NO_STT_MODEL_DISCOVERY='1',
    )
    return env


def _interpreter() -> str:
    """The project's own .venv Python when there is one: the system one usually lacks fastapi."""
    venv = ROOT / '.venv'
    for candidate in (venv / 'Scripts' / 'python.exe', venv / 'bin' / 'python'):
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def _remove_tree(folder) -> None:
    """Delete `folder` even when git left read-only objects in it (Windows); ignore what stays."""

    def make_writable_and_retry(remover, path, _error):
        try:
            os.chmod(path, stat.S_IWRITE)
            remover(path)
        except OSError:
            pass

    folder = os.path.abspath(folder)
    # The \\?\ prefix lifts the 260 character limit; some tests build deeper trees on purpose.
    long_prefix = '\\\\?\\'
    if os.name == 'nt' and not folder.startswith(long_prefix):
        folder = long_prefix + folder
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(folder, onexc=make_writable_and_retry)
        else:
            shutil.rmtree(folder, onerror=make_writable_and_retry)
    except OSError:
        pass


def _kill_process_tree(process) -> None:
    """Kill a test together with everything it spawned (a real server, a fake CLI...).

    Killing only the parent leaves a grandchild holding the stdout pipe, and reading the output
    afterwards would hang just the same."""
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/T', '/F', '/PID', str(process.pid)], capture_output=True)
        else:
            os.killpg(process.pid, 9)
    except OSError:
        pass
    process.kill()


def _new_group_options() -> dict:
    """Popen options that start the test in its own process group, so the tree can be killed."""
    if os.name == 'nt':
        return {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP}
    return {'start_new_session': True}


def _clean_up_temp(folder) -> None:
    # A grandchild (server, fake CLI) may let go of its files a moment late, so try a few times.
    for _attempt in range(3):
        _remove_tree(folder)
        if not os.path.exists(folder):
            break
        time.sleep(0.5)
    else:
        _LEFTOVER_DIRS.append(folder)


def _run_one(command, env, cwd=ROOT, limit_s=None):
    """Run one test file in a temp folder of its own and delete that folder once it exits.

    tests/python/_paths.py does clean up at exit, but on Windows a sqlite handle still held by a
    module variable blocks the delete at that point, and JS tests do not clean up at all. So the
    folder is made HERE, with the same `nk-<pid>-` prefix _paths uses (a killed run gets swept
    too), TMP/TEMP/TMPDIR/NAOTA_TEST_TMP of the child point at it, and it is removed after the
    child is gone and the files are free. One level only: nesting would pass 260 characters on
    Windows.

    `limit_s` comes from --timeout. Past it the whole process tree is killed, the exit code is
    124 and the error output ends with a "QUÁ GIỜ" line. Without a limit one hung file keeps a CI
    machine busy for six hours and the log never says which file it was.
    """
    temp = tempfile.mkdtemp(prefix=f'nk-{os.getpid()}-')
    if sys.platform == 'darwin':
        # Resolve the /var symlink; the temp folder block in tests/python/_paths.py explains why.
        temp = os.path.realpath(temp)
    env = dict(env, TMP=temp, TEMP=temp, TMPDIR=temp, NAOTA_TEST_TMP=temp)
    try:
        process = subprocess.Popen(
            command,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            errors='replace',
            **_new_group_options(),
        )
        try:
            stdout, stderr = process.communicate(timeout=limit_s)
            exit_code = process.returncode
        except subprocess.TimeoutExpired:
            _kill_process_tree(process)
            try:
                stdout, stderr = process.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                stdout, stderr = '', ''
            exit_code = _TIMED_OUT
            stderr = (stderr or '') + (
                f'\nQUÁ GIỜ: chạy quá {limit_s} giây, đã dừng cả cây tiến trình.\n'
            )
        return subprocess.CompletedProcess(command, exit_code, stdout, stderr)
    finally:
        _clean_up_temp(temp)


def doc_thoi_gian() -> dict:
    """The stored duration of each file in seconds, or {} when the file is missing or broken."""
    try:
        stored = json.loads(TIMINGS.read_text(encoding='utf-8'))['giay']
        return {name: float(seconds) for name, seconds in stored.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def _repo_copies(count: int) -> list:
    """`count` private copies of the repo, one for each parallel worker.

    The app keeps its default state INSIDE the source tree (server/*.json, server/*.db, brains/)
    and many tests read and write exactly there. One file at a time that is harmless; four at a
    time they trip over each other: CI once failed test_chat_disconnect because another file
    wrote into `brains/Brain Default` in the middle of its chat turn. Pointing
    NAOTA_STATE_DIR/BRAINS_DIR elsewhere is no cure, it breaks tests that `setdefault` those two
    themselves and code that looks for modules in STATE_DIR. A copy keeps every default path, so
    each worker is a small version of the old one-by-one CI on a tree of its own.

    `.git` comes along (some tests read old commits) and so do uncommitted edits, so a developer
    machine tests the code being edited. `.venv` is left out (large, and the interpreter still
    points at the original), as is `__pycache__`.
    """
    parent = Path(tempfile.mkdtemp(prefix=f'nk-{os.getpid()}-w'))
    skipped = shutil.ignore_patterns('.venv', '__pycache__')
    copies = []
    for index in range(count):
        target = parent / str(index)
        shutil.copytree(ROOT, target, symlinks=True, ignore=skipped)
        copies.append(target)
    return copies


def _duration_estimator(seconds_by_name: dict):
    """A function giving a file's expected seconds: its measurement, else the table's median."""
    measured = sorted(seconds_by_name.values())
    median = measured[len(measured) // 2] if measured else 1.0
    return lambda name: seconds_by_name.get(name, median)


def chia_nhom(ten: list, so_nhom: int, giay: dict) -> list:
    """Split the names `ten` into `so_nhom` groups of about the same total duration.

    The split is deterministic, so every machine computes the same groups: the heaviest file
    goes first, and each file joins whichever group is lightest at that moment (lowest index on
    a tie). A file without a measurement (a new test) counts as the median.

    Each group stays heaviest first, so in a parallel run the longest file starts earliest. An
    empty list, a repeated name, an empty group, or groups whose union differs from the input
    are all ERRORS, never skipped quietly.
    """
    if so_nhom < 1:
        raise ValueError(f'số nhóm phải >= 1, nhận {so_nhom}')
    if not ten:
        raise ValueError('không tìm thấy test nào để chia nhóm')
    if len(set(ten)) != len(ten):
        raise ValueError('danh sách test có tên trùng')
    weight = _duration_estimator(giay)

    groups = [[] for _ in range(so_nhom)]
    loads = [0.0] * so_nhom
    for name in sorted(ten, key=lambda name: (-weight(name), name)):
        lightest = min(range(so_nhom), key=lambda index: (loads[index], index))
        groups[lightest].append(name)
        loads[lightest] += weight(name)

    placed = [name for group in groups for name in group]
    if len(placed) != len(set(placed)) or set(placed) != set(ten):
        raise RuntimeError('chia nhóm hỏng: hợp các nhóm khác danh sách test')
    empty = [index + 1 for index, group in enumerate(groups) if not group]
    if empty:
        raise ValueError(f'nhóm {empty} không có test nào ({len(ten)} test cho {so_nhom} nhóm)')
    return groups


def _parse_shard(text: str) -> tuple:
    number, _, total = text.partition('/')
    shard = (int(number), int(total))
    if not 1 <= shard[0] <= shard[1]:
        raise ValueError(f'--shard phải dạng i/N với 1 <= i <= N, nhận {text}')
    return shard


def doc_tham_so(args: list) -> dict:
    """Read the command line. `--jobs 4` and `--jobs=4` mean the same.

    Anything that does not start with `-` filters by file name, as it always has."""
    options = {
        'ver': False,
        'js': False,
        'py': False,
        'jobs': 1,
        'shard': None,
        'plan': None,
        'timeout': None,
        'update': False,
        'loc': [],
    }
    pending = iter(args)
    for arg in pending:
        name, has_equals, value = arg.partition('=')
        if name in _VALUED_OPTIONS:
            if not has_equals:
                value = next(pending, None)
                if value is None:
                    raise ValueError(f'{name} cần một giá trị')
            if name == '--shard':
                options['shard'] = _parse_shard(value)
                continue
            key = name[2:]
            options[key] = int(value)
            if options[key] < 1:
                raise ValueError(f'{name} phải >= 1')
        elif arg == '-v':
            options['ver'] = True
        elif arg in ('--js', '--py'):
            options[arg[2:]] = True
        elif arg == '--update-timings':
            options['update'] = True
        elif arg.startswith('-'):
            raise ValueError(f'không hiểu tham số {arg}')
        else:
            options['loc'].append(arg)
    return options


def _collect(options: dict, python: str, node) -> list:
    """(command, file name) for every test the options select."""
    found = []
    if not options['js']:
        found += [([python, str(path)], path.name) for path in sorted(PY_DIR.glob('test_*.py'))]
    if not options['py']:
        if node:
            js_files = list(JS_DIR.glob('test_*.js')) + list(JS_DIR.glob('test_*.mjs'))
            found += [([node, str(path)], path.name) for path in sorted(js_files)]
        else:
            print('BỎ QUA test JS: không tìm thấy node trong PATH')
    wanted = [word.lower() for word in options['loc']]
    if wanted:
        found = [(cmd, name) for cmd, name in found if any(w in name.lower() for w in wanted)]
    return found


def _print_plan(groups: list, measured: dict) -> None:
    total = len(groups)
    for number, group in enumerate(groups, 1):
        minutes = sum(map(_duration_estimator(measured), group)) / 60
        unmeasured = sum(name not in measured for name in group)
        print(
            f'Nhóm {number}/{total}: {len(group)} file, ước {minutes:.1f} phút '
            f'({unmeasured} file chưa có số đo)'
        )
        for name in group:
            print(f'  {name}')
    print(f'Tổng {sum(len(group) for group in groups)} file, không trùng, không sót.')


def _save_timings(measured_now: dict, ra) -> None:
    """Merge this run's durations into TIMINGS, dropping files that no longer exist."""
    still_there = {path.name for path in PY_DIR.glob('test_*.py')}
    still_there |= {path.name for path in JS_DIR.glob('test_*.*js')}
    merged = {name: s for name, s in doc_thoi_gian().items() if name in still_there}
    merged.update({name: round(s, 1) for name, s in measured_now.items()})
    payload = {
        '_ghi_chu': 'Thời gian chạy từng file test (giây), chỉ để chia nhóm CI cho đều. '
        'Cập nhật: python tests/run.py --py --jobs 4 --update-timings',
        'giay': dict(sorted(merged.items())),
    }
    TIMINGS.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    ra(f'Đã ghi {len(measured_now)} số đo vào {TIMINGS.relative_to(ROOT)}')


def _print_tail(ra, text, line_count: int) -> None:
    for line in (text or '').split('\n')[-line_count:]:
        ra('       ' + line)


def main() -> int:
    try:
        options = doc_tham_so(sys.argv[1:])
    except ValueError as e:
        print(f'Lỗi tham số: {e}')
        return 2
    verbose = options['ver']

    python = _interpreter()
    node = shutil.which('node')
    # Every run, even of a test that skips _paths.py, gets the scrubbed environment in which no
    # real judge or learning engine can be built: agent_judge.Judge refuses any model call that
    # is not marked as a fake engine.
    env = child_env()

    selected = _collect(options, python, node)
    if not selected:
        print('Không có test nào khớp.')
        return 1

    group_label = ''
    if options['plan'] or options['shard']:
        group_count = options['plan'] or options['shard'][1]
        measured = doc_thoi_gian()
        try:
            groups = chia_nhom([name for _, name in selected], group_count, measured)
        except (ValueError, RuntimeError) as e:
            print(f'Lỗi chia nhóm: {e}')
            return 2
        if options['plan']:
            _print_plan(groups, measured)
            return 0
        command_of = {name: cmd for cmd, name in selected}
        shard_number = options['shard'][0]
        selected = [(command_of[name], name) for name in groups[shard_number - 1]]
        group_label = f' (nhóm {shard_number}/{group_count})'

    # Flush every line: without a terminal Python buffers stdout, so a background or piped run
    # would print nothing until the end, which is exactly when progress matters least.
    def ra(line=''):
        print(line, flush=True)

    # With several workers each one borrows a repo copy and hands it back when done (see
    # _repo_copies). Only test paths are moved into the copy; the interpreter stays the
    # original .venv.
    jobs = options['jobs']
    free_trees = queue.Queue()
    trees = _repo_copies(jobs) if jobs > 1 else [ROOT]
    for tree in trees:
        free_trees.put(tree)
    tests_dir = ROOT / 'tests'

    def run_timed(command):
        tree = free_trees.get()
        try:
            moved = [
                str(tree / Path(part).relative_to(ROOT))
                if Path(part).is_relative_to(tests_dir)
                else part
                for part in command
            ]
            started = time.perf_counter()
            result = _run_one(moved, env, cwd=tree, limit_s=options['timeout'])
            return result, time.perf_counter() - started
        finally:
            free_trees.put(tree)

    on_ci = os.environ.get('GITHUB_ACTIONS') == 'true'
    ra(f'Chạy {len(selected)} test{group_label} bằng {python}, {jobs} file cùng lúc\n')
    do, red_results, seconds_by_name = [], [], {}
    clock_start = time.perf_counter()

    def bao(position, ten, result, seconds):
        seconds_by_name[ten] = seconds
        slow = f'  ({seconds:.0f}s)' if seconds >= 5 else ''
        counter = f'[{position:>2}/{len(selected)}]'
        if result.returncode == 0:
            ra(f'  {counter} ok   {ten}{slow}')
            return
        ra(f'  {counter} ĐỎ   {ten}{slow}')
        do.append(ten)
        red_results.append((ten, result))
        if verbose and not on_ci:
            _print_tail(ra, result.stdout, 25)
            _print_tail(ra, result.stderr, 15)

    # Timing tests wait until the shared part is over and then run on their own (see CHAY_RIENG).
    def runs_alone(name):
        return jobs > 1 and name in CHAY_RIENG

    shared = [(cmd, name) for cmd, name in selected if not runs_alone(name)]
    alone = [(cmd, name) for cmd, name in selected if runs_alone(name)]
    position = 0
    # A worker only waits on one child process, so threads are enough.
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        pending = {pool.submit(run_timed, cmd): name for cmd, name in shared}
        for future in as_completed(pending):
            position += 1
            bao(position, pending[future], *future.result())
    for cmd, name in alone:
        position += 1
        bao(position, name, *run_timed(cmd))

    # A file that went red beside others gets one more run ON ITS OWN, and that run is the one
    # that counts: one file at a time is what the old CI asked for. A perf test once failed (p95
    # 412 ms over 250 ms) only because three other files were running, and CHAY_RIENG cannot know
    # every timing test in advance. Truly broken code stays red when run alone. Files that timed
    # out are not retried (a hang happened on an idle machine too), and neither is anything when
    # more than _RERUN_LIMIT files are red (something is really wrong then, and retrying would
    # only make CI longer). Every rescued file is named, so it can be made sturdier or added to
    # CHAY_RIENG.
    rescued = []
    if jobs > 1:
        command_of = {name: cmd for cmd, name in selected}
        retry = [
            name
            for name, result in red_results
            if result.returncode != _TIMED_OUT and name not in CHAY_RIENG
        ]
        if len(retry) > _RERUN_LIMIT:
            ra(
                f'\n{len(retry)} file đỏ khi chạy chung: quá nhiều để là nhiễu do chạy song song, '
                'không chạy lại.'
            )
            retry = []
        for name in retry:
            result, _seconds = run_timed(command_of[name])
            if result.returncode == 0:
                ra(f'  chạy lại một mình: ok   {name}  (đỏ khi chạy chung với file khác)')
                rescued.append(name)
            else:
                ra(f'  chạy lại một mình: ĐỎ   {name}')
                red_results.append((name, result))
        do = [name for name in do if name not in rescued]
        red_results = [(name, result) for name, result in red_results if name not in rescued]
        # One output per file: the solo run was appended last, so it replaces the shared one.
        red_results = list({name: (name, result) for name, result in red_results}.values())

    elapsed = time.perf_counter() - clock_start
    if jobs > 1:
        _remove_tree(trees[0].parent)
    # On CI print the FULL output of every red file at the end (in a parallel run it would
    # interleave if printed as it came), one collapsible group per file on the Actions page.
    if on_ci:
        for name, result in red_results:
            ra(f'::group::Output của {name} (mã thoát {result.returncode})')
            ra(result.stdout or '')
            ra(result.stderr or '')
            ra('::endgroup::')
    slowest = sorted(seconds_by_name.items(), key=lambda item: -item[1])[:10]
    ra('\nChậm nhất: ' + ', '.join(f'{name} {s:.0f}s' for name, s in slowest))
    if rescued:
        ra(
            'Đỏ khi chạy chung, xanh khi chạy một mình (nên làm chắc hơn hoặc thêm vào '
            'CHAY_RIENG): ' + ', '.join(rescued)
        )
    green = len(selected) - len(do)
    ra(f'{green}/{len(selected)} xanh{group_label} trong {elapsed:.0f} giây')

    if options['update']:
        _save_timings(seconds_by_name, ra)

    summary_path = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary_path:
        with open(summary_path, 'a', encoding='utf-8') as summary:
            summary.write(
                f'### Test{group_label}: {green}/{len(selected)} xanh trong {elapsed / 60:.1f} phút\n'
            )
            for t in do:
                summary.write(f'- ĐỎ `{t}`\n')
            for name in rescued:
                summary.write(f'- Xanh khi chạy một mình, đỏ khi chạy chung: `{name}`\n')
    if do:
        ra("ĐỎ: " + ", ".join(do))
        ra('Chạy lại một cái để xem chi tiết:  python tests/run.py <tên> -v')
        return 1
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    finally:
        for leftover in _LEFTOVER_DIRS:
            _remove_tree(leftover)
