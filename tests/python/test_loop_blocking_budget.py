"""The event loop is for people, not for disk work (performance stage 3).

The complaint: pages and chat switches "delay mấy giây". Naota runs every page, chat turn, hub
call and background job on ONE asyncio loop, so a SQLite or file call made inside an
`async def` freezes every click until it returns (the Kanban dispatcher measured 0.3-1.2 s a
time). Stages 0 and 3 moved the known offenders onto worker threads, taking 347 call sites down
to 218; this test keeps it there.

tools/loop_audit.py counts, per server module, the blocking calls made straight inside an
`async def`. The test fails when a module's count rises above loop_blocking_budget.json and
lists the new call sites. The fix is to hand the work to a thread
(`await asyncio.to_thread(fn, ...)`), or to make a route that never awaits a plain `def`, which
FastAPI then runs in its thread pool. A count that went DOWN passes; lock the gain in with

    python tests/python/test_loop_blocking_budget.py --update

    python tests/run.py loop_blocking_budget
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import sys

sys.path.insert(0, str(ROOT / 'tools'))
import loop_audit  # noqa: E402

BUDGET = ROOT / 'tests' / 'python' / 'loop_blocking_budget.json'
# The total after stage 3; the budget may only shrink from here.
STAGE_3_TOTAL = 218

fails = []


def check(label, passed, detail=''):
    note = f'\n{detail}' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        fails.append(label)


sites_by_module = loop_audit.audit()
counts_now = loop_audit.counts(sites_by_module)

if '--update' in sys.argv:
    BUDGET.write_text(json.dumps(counts_now, indent=1, sort_keys=True) + '\n', encoding='utf-8')
    print(
        f'recorded {sum(counts_now.values())} call sites in {len(counts_now)} modules -> {BUDGET.name}'
    )
    raise SystemExit(0)

budget = json.loads(BUDGET.read_text(encoding='utf-8'))


def listed_sites(module):
    return '\n'.join(
        f'    server/{module}:{line} {function}: {call}'
        for line, function, call in sites_by_module.get(module, [])
    )


for module, count in sorted(counts_now.items()):
    allowed = budget.get(module, 0)
    check(
        f'{module}: {count} blocking calls on the event loop (budget {allowed})',
        count <= allowed,
        '  New blocking work inside an async function. Hand it to a thread or make the route a '
        f'plain def:\n{listed_sites(module)}',
    )

improved = {
    module: (budget[module], counts_now.get(module, 0))
    for module in budget
    if counts_now.get(module, 0) < budget[module]
}
if improved:
    changes = ', '.join(
        f'{module} ({before} -> {after})' for module, (before, after) in sorted(improved.items())
    )
    print('note: fewer than the budget in ' + changes + ': run with --update to lock the gain in')
check(
    'the budget only ever goes down from the stage 3 level (218)',
    sum(budget.values()) <= STAGE_3_TOTAL,
    sum(budget.values()),
)

import ast  # noqa: E402

# Two direct calls should count; the two handed to a thread (directly or via a nested def) not.
SAMPLE_HANDLER = """
async def handler(store, p):
    store.append_message(1)
    p.read_text()
    await asyncio.to_thread(store.get_messages, 1)
    def inner():
        return p.read_text()
    return await asyncio.to_thread(inner)
"""
handler = ast.parse(SAMPLE_HANDLER).body[0]
counted = [call for _, call in loop_audit.blocking_calls(handler)]
check(
    'the audit counts direct blocking calls and nothing handed to a thread',
    counted == ['store.append_message', 'p.read_text'],
    counted,
)
for relative in ('tools/loop_audit.py', 'tests/python/test_loop_blocking_budget.py'):
    text = (ROOT / relative).read_text(encoding='utf-8')
    check(f'{relative} has no long dash', chr(0x2014) not in text and chr(0x2013) not in text)

print()
print(('FAIL - ' + str(len(fails)) + ' check(s)') if fails else 'PASS - test_loop_blocking_budget')
raise SystemExit(1 if fails else 0)
