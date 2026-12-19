"""Time the hot spots that used to block the event loop; run it BEFORE and AFTER stage 1.

    cd server && python bench_hotpath.py                  # default brain
    cd server && python bench_hotpath.py "D:\\path\\brain" # a specific brain

This is the yardstick of the server restructuring (tai-cau-truc-server). Stage 1 is accepted when
build_system_prompt stays under 40 ms, GET /brains under 10 ms and import main under 1400 ms.

It is NOT a test: there is no pass or fail, which is why the file name does not start with test_ and CI never
picks it up. Run it by hand when you need the numbers.

Only real data (NAOTA_STATE_DIR left alone) gives meaningful numbers. Everything is a read, except that
build_system_prompt lets system_sync mirror skills into .claude/skills; the app does that on every chat turn
anyway, so it is not a side effect of the bench.
"""

import contextlib
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

REPEAT = 5
_LABEL_WIDTH = 42


def _elapsed_ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000


def _report_failure(label: str, exc: Exception) -> None:
    print(f'  {label:<{_LABEL_WIDTH}} LỖI: {type(exc).__name__}: {exc}')


def bench(label, fn, repeat=REPEAT):
    """Run once to warm the OS cache, then time `repeat` runs and print the median (None if a run fails)."""
    samples = []
    for attempt in range(repeat + 1):
        started = time.perf_counter()
        try:
            fn()
        except Exception as exc:
            _report_failure(label, exc)
            return None
        if attempt:
            samples.append(_elapsed_ms(started))
    middle = statistics.median(samples)
    spread = f'(min {min(samples):.1f} / max {max(samples):.1f})'
    print(f'  {label:<{_LABEL_WIDTH}} {middle:8.1f} ms   {spread}')
    return middle


def _child_run_ms(code: str) -> float:
    started = time.perf_counter()
    subprocess.run([sys.executable, '-c', code], cwd=HERE, capture_output=True)
    return _elapsed_ms(started)


def bench_import_main():
    """Timed in a child process, since this process has already imported main. The bare interpreter start-up is
    subtracted so only the real import cost remains."""
    bare = statistics.median(_child_run_ms('pass') for _ in range(3))
    loaded = statistics.median(_child_run_ms('import main') for _ in range(3))
    cost = loaded - bare
    label = 'import main (trừ khởi động interpreter)'
    print(f'  {label:<{_LABEL_WIDTH}} {cost:8.1f} ms   (interpreter trần {bare:.0f} ms)')
    return cost


def _print_size(root, skill_router) -> None:
    try:
        markdown_files = sum(1 for _ in Path(root).rglob('*.md'))
        skills = len(skill_router.list_skills(root))
    except Exception as exc:
        print(f'Quy mô: không đếm được ({exc})\n')
        return
    print(f'Quy mô: {markdown_files} file .md, {skills} skill\n')


def _print_baseline(prompt_ms) -> None:
    print('\n== Đối chiếu với baseline giai đoạn 1 (brain 623 md / 30 skill) ==')
    for line in (
        '  Số dưới đây là thời gian CPU/đĩa của từng hàm. Với các hàm đã chuyển sang',
        '  to_thread thì con số này KHÔNG còn là thời gian chặn event loop - phần đó',
        '  được đo riêng bằng độ trễ nhịp tim trong test_brains_dem và test_kanban_snapshot.',
    ):
        print(line)
    if prompt_ms is None:
        print('  build_system_prompt: không đo được')
    else:
        print(f'  build_system_prompt   baseline 150,8 ms -> nay {prompt_ms:.1f} ms   (đích < 60)')
    print('  GET /brains           baseline 136,1 ms  (nay chạy trong thread)')
    print('  import main           baseline 2.263 ms  (đích < 1.400)')


def main_():
    brain = sys.argv[1] if len(sys.argv) > 1 else 'brain'

    print('Nạp main...', flush=True)
    started = time.perf_counter()
    import main  # noqa: E402
    import plugins_host  # noqa: E402
    import skill_router  # noqa: E402
    import usage_index  # noqa: E402

    print(f'  (lần nạp trong tiến trình này: {_elapsed_ms(started):.0f} ms)\n')

    root = main._brain_root(brain)
    print(f'Brain: {root}')
    _print_size(root, skill_router)

    print(
        '== Đường nóng system prompt (chạy mỗi lượt chat, mỗi task, mỗi nhắc hẹn, mỗi tick loop) =='
    )
    prompt_ms = bench('build_system_prompt()', lambda: main.build_system_prompt(brain))
    prompt_parts = (
        ('  skill_router.list_skills()', lambda: skill_router.list_skills(root)),
        ('  plugins_host.describe()', lambda: plugins_host.describe(str(root))),
        ('  _gather_capabilities()', lambda: main._gather_capabilities(root)),
        ('  _naota_capability_summary()', lambda: main._naota_capability_summary(brain)),
        ('  _skill_router_block()', lambda: main._skill_router_block(brain, root)),
    )
    for label, step in prompt_parts:
        bench(label, step)

    print('\n== Endpoint dashboard gọi lúc boot ==')
    # The bare core is timed, not the route handler. A handler is only a shell around `await to_thread(core)`, so
    # calling it here would add event-loop set-up and a thread hop to the number, and would bring back the
    # handler-called-as-a-function pattern an earlier fix removed (see test_handler_khong_goi_truc_tiep).
    bench('GET /brains (_list_brains_sync)', lambda: main._list_brains_sync())

    print('\n== Truy vấn usage (chạy trong to_thread, KHÔNG còn chặn loop) ==')
    bench('usage_index.summary()', lambda: usage_index.summary())
    bench('usage_index.insights()', lambda: usage_index.insights())

    print('\n== Chi phí khởi động ==')
    bench_import_main()

    _print_baseline(prompt_ms)


if __name__ == '__main__':
    main_()
