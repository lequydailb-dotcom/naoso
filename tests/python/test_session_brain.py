"""The Token page labels each session with the right project, and the metric cards are gone for good.

    python tests/run.py session_brain

Why this exists:
- Project label: every Claude engine runs with cwd set to the project root rather than the brain
  folder, and Claude Code's raw log records only cwd. Telegram chats, background work and
  dashboard jobs therefore all collapsed into one project ("naota" on a PC, "app" in Docker).
  The engine now records which brain each session belongs to (session_brain.py), and the usage
  index takes the brain's name as the label.
- Metric cards: the left-column card panel left the UI long ago, yet its machinery (/metrics plus
  a job spawning an agent with MCP) kept feeding a hidden stub; the VPS log showed 402 of 502
  sessions in project "app" came from it. It is removed entirely, and the checks below stop
  anyone from rebuilding it by accident.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-sbrain-')

import session_brain  # noqa: E402
import usage_parsers as up  # noqa: E402

failed_names = []


def check(name, passed):
    print(('  OK   ' if passed else '  FAIL ') + name)
    if not passed:
        failed_names.append(name)


# Part 1: the session -> brain map that session_brain keeps on disk.
FIRST_BRAIN = r'D:\Project\naota\brains\My Second Brain'
SECOND_BRAIN = r'D:\Project\naota\brains\Brain Default'

session_brain.record('sid-abc', FIRST_BRAIN)
check('ghi/doc duoc', session_brain.mapping().get('sid-abc', '').endswith('My Second Brain'))

session_brain.record('sid-abc', SECOND_BRAIN)
check('ghi de cung session_id (khong nhan doi)', len(session_brain.mapping()) == 1)
check('ghi de lay gia tri moi', session_brain.mapping()['sid-abc'].endswith('Brain Default'))

for empty_case in (('', 'x'), ('sid-x', '')):
    session_brain.record(*empty_case)
check('bo qua doi so rong', len(session_brain.mapping()) == 1)


# Part 2: the label the token index puts on one assistant line.
def assistant_log_line(session_id, cwd):
    usage = {
        'input_tokens': 10,
        'output_tokens': 5,
        'cache_read_input_tokens': 100,
        'cache_creation_input_tokens': 0,
    }
    return {
        'type': 'assistant',
        'sessionId': session_id,
        'cwd': cwd,
        'entrypoint': 'sdk-py',
        'timestamp': '2026-07-25T10:00:00Z',
        'message': {'model': 'claude-sonnet-5', 'usage': usage},
    }


known_brains = {'sid-1': '/data/brains/My Second Brain'}

mapped = up.parse_claude_line(assistant_log_line('sid-1', '/app'), set(), known_brains)
check('tra duoc brain -> nhan la ten brain', mapped and mapped['project'] == 'My Second Brain')

unmapped = up.parse_claude_line(assistant_log_line('sid-2', '/app'), set(), known_brains)
check('khong tra duoc brain -> giu nhan theo cwd', unmapped and unmapped['project'] == 'app')

no_map_given = up.parse_claude_line(assistant_log_line('sid-1', '/app'), set())
check(
    'khong truyen map -> giu nhan theo cwd (tuong thich nguoc)',
    no_map_given and no_map_given['project'] == 'app',
)

check(
    'nhan brain khong lam hong so token',
    mapped and mapped['input'] == 10 and mapped['output'] == 5 and mapped['cache_read'] == 100,
)


# Part 3: regression guard, nothing of the metric cards may come back.
def repo_text(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


main_py = repo_text('server', 'main.py')
app_js = repo_text('dashboard', 'app.js')
index_html = repo_text('dashboard', 'index.html')
style_css = repo_text('dashboard', 'style.css')
system_prompt = repo_text('CLAUDE.md')

check('server: khong con endpoint /metrics', '@app.get("/metrics")' not in main_py)
check('server: khong con cache metrics', '_METRICS_CACHE' not in main_py)
removed_js_names = ('loadMetrics', 'renderMetrics', 'metricCards', 'savedMetrics', 'NAOTA_METRICS')
check('dashboard: app.js sach', not any(name in app_js for name in removed_js_names))
check('dashboard: index.html khong con stub', 'metricsStub' not in index_html)
check('dashboard: style.css khong con .metric-', '.metric-' not in style_css)
check('system prompt: khong con bat nhung NAOTA_METRICS', 'NAOTA_METRICS' not in system_prompt)

# NAOTA_* control blocks still have to be stripped before plain-text channels: old memories in a
# brain may still mention NAOTA_METRICS, so a model can embed one, and it must not reach Telegram.
import channel_context  # noqa: E402

stripped = channel_context.strip_control_blocks(
    'Báo cáo xong.\n\n<!-- NAOTA_METRICS: [{"label":"Doanh thu","value":"250k"}] -->'
)
check(
    'khoi la van bi boc khoi kenh chu thuan',
    'NAOTA_METRICS' not in stripped and '<!--' not in stripped and 'Báo cáo xong.' in stripped,
)

print()
if failed_names:
    print(f'FAILED {len(failed_names)}: ' + '; '.join(failed_names))
    sys.exit(1)
print('PASS - tat ca')
