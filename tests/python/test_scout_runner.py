"""How main.py runs a naota_scout job: `main._scout_run` sets up a read-only background run.

Run alone: python tests/run.py scout_runner   (no network; no real engine starts)

scout.py itself blocks nested scouts and limits the run. Whether a scout can write files or take
actions, though, depends on the engine the host builds for it, and that is what this file pins:
an allowlist of read tools only, the hub held at `suggest` for the scout's brain, the owner's
background engine tagged with the scout's name, a short system prompt of its own, a time limit,
and a tidy reply when the engine is not available. The tail end covers the Usage page line that
the hub's result meter feeds.
"""

from _paths import SERVER  # noqa: E402
import asyncio
import os
from tempfile import mkdtemp

os.environ['NAOTA_STATE_DIR'] = mkdtemp(prefix='naota-scout-runner-')

import main  # noqa: E402
import mcp_hub  # noqa: E402
import scout  # noqa: E402

failures = []


def check(label, passed, detail=None):
    note = '' if passed or detail is None else f'  [{detail}]'
    print(f'{"ok  " if passed else "FAIL"} {label}{note}')
    if not passed:
        failures.append(label)


calls = {}


class FakeEngine:
    """Stands in for the claude CLI engine: records how it was built and what it was asked."""

    up = True

    def __init__(self, **options):
        calls['engine_kw'] = options
        self.max_wall_s = None

    def is_available(self):
        return self.up

    async def query(self, prompt):
        calls['prompt'] = prompt
        for event in (
            {'type': 'tool_call', 'name': 'x'},
            {'type': 'usage', 'input': 1200, 'output': 80},
            {'type': 'final', 'content': 'FINDINGS: 42', 'tokens_in': 300, 'tokens_out': 20},
        ):
            yield event


class OfflineEngine(FakeEngine):
    up = False


def record_hub(cli, mode='full', brain=None):
    calls['hub_mode'] = mode
    calls['hub_brain'] = brain
    return cli


def record_swap(cli, mode=None, tag=None):
    calls['swap_mode'] = mode
    calls['swap_tag'] = tag
    return cli


main.claude_engine = FakeEngine
main._apply_mcp = record_hub
main._aux_swap = record_swap
main._loop_mcp_allow = lambda: ['mcp__naota']
BRAIN = mkdtemp(prefix='scout-runner-brain-')

check(
    'the host handed its runner to scout.py at import',
    scout._runner is main._scout_run and scout.available(),
)
result = asyncio.run(main._scout_run(BRAIN, 'PROMPT', 'scout-quick', 123))
built = calls['engine_kw']
tools = built['allowed_tools']
check(
    'the report and the token count come back',
    result['text'] == 'FINDINGS: 42' and result['usage'] == {'input': 1500, 'output': 100},
    result,
)
check(
    'only read tools and the hub are allowed',
    tools == ['Read', 'Glob', 'Grep', 'LS', 'mcp__naota'],
    tools,
)
check(
    'no write or shell tool is in the allowlist',
    set(tools).isdisjoint({'Write', 'Edit', 'Bash', 'WebFetch', 'Task'}),
)
check(
    "the scout has its own short prompt, not the brain's",
    built['system_prompt'] == scout.SYSTEM_PROMPT and len(built['system_prompt']) < 2500,
)
check("it works in the scout's own brain", built['cwd'] == BRAIN and calls['hub_brain'] == BRAIN)
check('the hub enforces the read-only level', calls['hub_mode'] == 'suggest')
check(
    "the owner's background engine is used, with the scout's tag",
    (calls['swap_mode'], calls['swap_tag'], built['tag'])
    == ('suggest', 'scout-quick', 'scout-quick'),
)
check('the prompt is passed through untouched', calls['prompt'] == 'PROMPT')

main.claude_engine = OfflineEngine
result = asyncio.run(main._scout_run(BRAIN, 'PROMPT', 'scout', 60))
check(
    'an engine that is not ready answers cleanly, nothing runs',
    result['text'] == '' and 'not ready' in result['error'],
    result,
)


# Usage page: the insight line is built from the numbers the hub keeps about tool results.
def meter(sent, saved, saved_pct, saved_tokens, stored, shaping, tool_sent):
    snapshot = {
        'calls': 40,
        'raw_chars': 2_400_000,
        'sent_chars': sent,
        'saved_chars': saved,
        'saved_pct': saved_pct,
        'saved_tokens_est': saved_tokens,
        'stored': stored,
        'over_cap': 20,
        'shaping_on': shaping,
        'by_tool': [
            {
                'source': 'POS',
                'tool': 'pos_order',
                'calls': 20,
                'raw_chars': 2_000_000,
                'sent_chars': tool_sent,
            }
        ],
    }
    return lambda days=7, top=10: snapshot


original_stats = mcp_hub.result_size_stats
check('nothing measured: no line on the Usage page', main._tool_result_insight() is None)

mcp_hub.result_size_stats = meter(60_000, 2_340_000, 97.5, 780_000, 12, True, 40_000)
line = main._tool_result_insight()
check(
    'with savings: one info line with the share kept out and the heaviest tool',
    line
    and line['level'] == 'info'
    and '97.5%' in line['title']
    and 'POS pos_order' in line['detail'],
    line,
)

mcp_hub.result_size_stats = meter(2_400_000, 0, 0.0, 0, 0, False, 2_000_000)
line = main._tool_result_insight()
check(
    'switched off with large results: a warning that says so',
    line and line['level'] == 'warn' and '20' in line['detail'],
    line,
)
mcp_hub.result_size_stats = original_stats

from fastapi.testclient import TestClient  # noqa: E402

os.environ.setdefault('NAOTA_REQUIRE_LOGIN', '0')
reply = TestClient(main.app).get('/connect/result-stats?days=3')
answered = reply.status_code in (200, 401, 403)
check(
    'the stats endpoint answers',
    answered and (reply.status_code != 200 or 'saved_pct' in reply.json()),
    (reply.status_code, reply.text[:120]),
)

if failures:
    raise SystemExit(f'{len(failures)} FAIL: ' + '; '.join(failures))
print('All green')
