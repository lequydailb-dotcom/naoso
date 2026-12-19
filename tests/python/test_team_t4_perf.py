"""T4: performance regressions caught with a SCRIPTED engine (tools/team_adaptive_bench.py and
tools/team_adaptive_ui_bench.js).

Run with `python tests/run.py team_t4_perf -v`.

This is not a measurement (the real numbers live in team-chat-t4-bench). The bench runs here at a
small size, twice with different history lengths, and the checks rely on COUNTS, which are stable
on any machine, rather than on time: SQL reads for the message page and the team page do not grow
with the number of messages, every operation stays under an SQL cap, no real engine is built, and
the fake model turns are of the right kind. Time is used only as a loose bound on event loop lag
(p95 of a 10 ms timer) during the requests-only phase, over hundreds of samples, with no fixed
sleep. None of the earlier thresholds has been relaxed.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import subprocess
import sys
import tempfile
from pathlib import Path

fails = []
TOOLS = Path(ROOT) / 'tools'
MESSAGE_PAGE = 'GET /teams/{id}/messages (trang tin)'
TEAM_PAGE = 'GET /teams/{id} (trang nhóm)'
PULSE_PANEL = 'GET /agents/{slug}/pulse (khung nhịp)'
# Loose caps (roughly twice what was measured when the test was written): they catch an N+1
# regression, not ordinary jitter. The pulse panel read 17 statements at first and 29 once part L
# added the lessons section, still a constant.
SQL_CAPS = {
    MESSAGE_PAGE: (20, 0),
    TEAM_PAGE: (60, 0),
    'POST reaction nhóm': (60, 20),
    'POST reaction chat riêng': (60, 20),
    PULSE_PANEL: (45, 0),
}


def check(name, cond, extra=''):
    shown = f'  {str(extra)[:600]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        fails.append(name)


def run_tool(argv, timeout):
    return subprocess.run(argv, capture_output=True, text=True, encoding='utf-8', timeout=timeout)


def bench(messages_per_team):
    """Run the backend bench once and return its JSON report ({} when it wrote none)."""
    report = Path(tempfile.mkdtemp(prefix='t4-perf-')) / 'r.json'
    options = (
        ('--teams', 3),
        ('--messages', messages_per_team),
        ('--reactions', 60),
        ('--agents', 6),
        ('--runs', 12),
        ('--concurrency', 4),
        ('--judge-messages', 6),
        ('--pulse-ticks', 2),
    )
    argv = [sys.executable, '-X', 'utf8', str(TOOLS / 'team_adaptive_bench.py')]
    for flag, value in options:
        argv += [flag, str(value)]
    argv += ['--no-ui', '--out', str(report)]
    done = run_tool(argv, timeout=1200)
    check(
        f'bench {messages_per_team} tin mỗi nhóm chạy xong',
        done.returncode == 0,
        done.stderr[-1500:],
    )
    return json.loads(report.read_text(encoding='utf-8')) if report.is_file() else {}


def sql_row(report, op):
    return report.get('store_io_per_op', {}).get(op, {})


def raw_sql_rows(op):
    return small.get('store_io_per_op', {}).get(op), big.get('store_io_per_op', {}).get(op)


small = bench(60)
big = bench(600)

for label, report in (('nhỏ', small), ('lớn', big)):
    guard = report.get('real_engine_guard', {})
    check(
        f'bench {label}: không engine thật nào được dựng (chốt còn nguyên, chốt đếm 0 lần thử dựng)',
        guard.get('unguarded') == [] and guard.get('real_engine_build_attempts') == 0,
        report.get('real_engine_guard'),
    )
    fake_calls = report.get('concurrent_phase', {}).get('fake_model_calls', {})
    check(
        f'bench {label}: tin không @ mở lô phán xử giả và lượt nhóm giả (đúng loại lượt)',
        fake_calls.get('judge_batches', 0) >= 1 and fake_calls.get('team_turns', 0) >= 1,
        fake_calls,
    )
    check(
        f'bench {label}: ghi rõ không phải số đo VPS, không phải trình duyệt',
        'VPS' in report.get('note', ''),
    )

for op in (MESSAGE_PAGE, TEAM_PAGE):
    check(
        f'{op}: số câu SQL đọc không tăng theo số tin (60 và 600 tin mỗi nhóm)',
        sql_row(small, op).get('sql_reads_max') == sql_row(big, op).get('sql_reads_max'),
        raw_sql_rows(op),
    )
for op, (read_cap, write_cap) in SQL_CAPS.items():
    measured = sql_row(big, op)
    check(
        f'{op}: câu SQL đọc <= {read_cap}, ghi <= {write_cap}',
        measured
        and measured['sql_reads_max'] <= read_cap
        and measured['sql_writes_max'] <= write_cap,
        measured,
    )
small_pulse_reads = sql_row(small, PULSE_PANEL).get('sql_reads_max', -99)
big_pulse_reads = sql_row(big, PULSE_PANEL).get('sql_reads_max', 99)
check(
    f'{PULSE_PANEL}: số câu SQL đọc không tăng theo số tin (lệch tối đa 2)',
    abs(small_pulse_reads - big_pulse_reads) <= 2,
    raw_sql_rows(PULSE_PANEL),
)
lag = big.get('isolated_load_lag', {}).get('requests_only', {})
check(
    'pha chỉ có request: p95 độ trễ event loop < 50 ms (bộ hẹn giờ 10 ms, hàng trăm mẫu)',
    lag.get('samples', 0) >= 50 and lag.get('lag_p95_ms', 1e9) < 50,
    lag,
)

# Pure rendering under node (not a browser).
ui_argv = ['node', str(TOOLS / 'team_adaptive_ui_bench.js')]
for flag, value in (('--teams', 12), ('--messages', 120), ('--runs', 5)):
    ui_argv += [flag, str(value)]
ui_run = run_tool(ui_argv, timeout=600)
printed = ui_run.stdout.strip()
ui = json.loads(printed.splitlines()[-1]) if ui_run.returncode == 0 and printed else {}
check(
    'bench vẽ thuần chạy được, ghi rõ không phải trình duyệt',
    ui.get('kind') == 'pure_render_node_no_browser',
    ui_run.stderr,
)
two_tabs = ui.get('two_tabs_ws_reactions_simulated', {})
check(
    'mô phỏng hai tab nhận 20 gói reaction chạy xong, ghi rõ là mô phỏng (không gọi onTeamEvent)',
    two_tabs.get('events_per_run') == 20
    and two_tabs.get('tabs') == 2
    and 'mô phỏng' in two_tabs.get('note', '')
    and two_tabs.get('p95_ms', 1e9) < 2000,
    two_tabs,
)
check(
    'trang 120 tin vẽ dưới 250 ms (p95, ngưỡng rộng)',
    ui.get('message_page', {}).get('p95_ms', 1e9) < 250,
    ui.get('message_page'),
)

print(f'\n{len(fails)} FAIL' if fails else '\nOK')
raise SystemExit(1 if fails else 0)
