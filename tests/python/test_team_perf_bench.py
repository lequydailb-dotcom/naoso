"""Team chat T4: tools/team_perf_bench.py still runs end to end.

python tests/run.py team_perf_bench -v

A smoke run on tiny numbers (2 teams, 40 messages, 2 runs). The timings it writes are not judged
here; only the shape of the report is.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import subprocess
import sys
import tempfile
from pathlib import Path

TEAM_ROUTES = {'GET /teams', 'GET /teams/{id}', 'GET /teams/{id}/queue', 'GET /teams/{id}/search'}
BENCH_ARGS = {'--teams': '2', '--messages': '40', '--runs': '2'}

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:400]}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


report_path = Path(tempfile.mkdtemp(prefix='team-bench-')) / 'r.json'
command = [sys.executable, '-X', 'utf8', str(ROOT / 'tools' / 'team_perf_bench.py')]
for flag, value in BENCH_ARGS.items():
    command += [flag, value]
command += ['--out', str(report_path)]
bench = subprocess.run(command, capture_output=True, text=True, encoding='utf-8', timeout=600)

check('script đo chạy xong', bench.returncode == 0, bench.stderr[-800:])
report = json.loads(report_path.read_text(encoding='utf-8')) if report_path.is_file() else {}
routes = report.get('routes', {})
check(
    'ghi rõ là số đo API phía server trên máy local, kèm máy đo',
    report.get('kind') == 'api_server_side_local'
    and 'VPS' in report.get('note', '')
    and report.get('machine', {}).get('platform'),
    report,
)
check(
    'đo đủ các route nhóm, có trung vị và p95',
    TEAM_ROUTES <= set(routes)
    and all('median_ms' in timing and 'p95_ms' in timing for timing in routes.values()),
    report.get('routes'),
)
first_load = report.get('open_team_loads', {})
check('mở nhóm chỉ tải trang đầu', first_load.get('messages') == 20, report.get('open_team_loads'))
raise SystemExit(1 if failures else 0)
