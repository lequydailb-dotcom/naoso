"""The event loop belongs to the people using Naota, not to disk work (performance stage 3).

What owners felt: opening a page or switching chats would "delay mấy giây". Every page, chat turn,
hub call and background job shares ONE asyncio loop, so a SQLite or file call made directly inside
an `async def` stalls every click until it is done (the Kanban dispatcher was measured at 0.3 to
1.2 s per call). Stages 0 and 3 moved the known culprits to worker threads, bringing 347 call sites
down to 218, and this test holds the line there.

tools/loop_audit.py counts, module by module, the blocking calls sitting directly in an
`async def`. A module whose count climbs above loop_blocking_budget.json fails here, with its new
call sites listed. Fix it by moving the work to a thread (`await asyncio.to_thread(fn, ...)`), or
by turning a route that never awaits into a plain `def`, which FastAPI runs in its thread pool. A
count that went DOWN is fine; record the improvement with

    python tests/python/test_loop_blocking_budget.py --update

    python tests/run.py loop_blocking_budget
"""

from _paths import ROOT  # noqa: E402
import ast
import json
import sys

sys.path.insert(0, str(ROOT / 'tools'))
import loop_audit  # noqa: E402

BUDGET_FILE = ROOT / 'tests' / 'python' / 'loop_blocking_budget.json'
# Where stage 3 left the total; from here the budget is only allowed to shrink.
STAGE_3_TOTAL = 218

failures = []


def check(label, passed, detail=''):
    suffix = f'\n{detail}' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


sites_by_module = loop_audit.audit()
current_counts = loop_audit.counts(sites_by_module)

if '--update' in sys.argv:
    budget_text = json.dumps(current_counts, indent=1, sort_keys=True) + '\n'
    BUDGET_FILE.write_text(budget_text, encoding='utf-8')
    total = sum(current_counts.values())
    print(f'recorded {total} call sites in {len(current_counts)} modules -> {BUDGET_FILE.name}')
    raise SystemExit(0)

budget = json.loads(BUDGET_FILE.read_text(encoding='utf-8'))


def describe_sites(module):
    rows = sites_by_module.get(module, [])
    return '\n'.join(
        f'    server/{module}:{line} {function}: {call}' for line, function, call in rows
    )


HOW_TO_FIX = (
    '  New blocking work inside an async function. Hand it to a thread or make the route a '
    'plain def:\n'
)
for module, count in sorted(current_counts.items()):
    allowed = budget.get(module, 0)
    check(
        f'{module}: {count} blocking calls on the event loop (budget {allowed})',
        count <= allowed,
        HOW_TO_FIX + describe_sites(module),
    )

below_budget = sorted(
    (module, budget[module], current_counts.get(module, 0))
    for module in budget
    if current_counts.get(module, 0) < budget[module]
)
if below_budget:
    summary = ', '.join(f'{module} ({before} -> {after})' for module, before, after in below_budget)
    print('note: fewer than the budget in ' + summary + ': run with --update to lock the gain in')
check(
    'the budget only ever goes down from the stage 3 level (218)',
    sum(budget.values()) <= STAGE_3_TOTAL,
    sum(budget.values()),
)

# Of the four calls below, the two made directly must be counted; the two passed to a thread
# (straight, or through a nested def) must not.
SAMPLE_HANDLER = """
async def handler(store, p):
    store.append_message(1)
    p.read_text()
    await asyncio.to_thread(store.get_messages, 1)
    def inner():
        return p.read_text()
    return await asyncio.to_thread(inner)
"""
sample_function = ast.parse(SAMPLE_HANDLER).body[0]
flagged = [call for _, call in loop_audit.blocking_calls(sample_function)]
check(
    'the audit counts direct blocking calls and nothing handed to a thread',
    flagged == ['store.append_message', 'p.read_text'],
    flagged,
)
LONG_DASHES = (chr(0x2014), chr(0x2013))
for relative in ('tools/loop_audit.py', 'tests/python/test_loop_blocking_budget.py'):
    source = (ROOT / relative).read_text(encoding='utf-8')
    check(f'{relative} has no long dash', not any(dash in source for dash in LONG_DASHES))

print()
print(f'FAIL - {len(failures)} check(s)' if failures else 'PASS - test_loop_blocking_budget')
raise SystemExit(1 if failures else 0)
