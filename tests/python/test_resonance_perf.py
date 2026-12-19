"""Resonance: speed of the goal card (a performance audit). No model calls, temp data only.

    python tests/run.py resonance_perf -v

1. goal_view reads a BOUNDED slice (newest assessment with results, newest work pass of the
   revision, 8 timeline rows, 3 trials) yet returns EXACTLY what the old read-everything-then-cut
   approach did. Compared over a long history with several revisions, mixed action kinds and
   result-less assessments in between.
2. The card API does not hold the event loop: a slow goal_view (simulated slow disk) runs in a
   worker thread, and a 10 ms timer keeps time while several GETs run at once.
3. HTTP responses carry a Server-Timing header (to tell Naota's own time from proxy time).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

state_dir = tempfile.mkdtemp(prefix='naota-resonance-perf-')
os.environ['NAOTA_STATE_DIR'] = state_dir

import resonance as R  # noqa: E402
import resonance_store as RS  # noqa: E402

failures = []


def check(name, cond, info=None):
    detail = '' if cond or info is None else f'  ({info})'
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


brain = str(Path(tempfile.mkdtemp(prefix='brain-perf-')).resolve())
AGENT = RS.Principal('agent', 'naota', brain)
OWNER = RS.Principal('owner', 'owner', brain)
STRANGER = RS.Principal('owner', 'owner', '/khac')
store = RS.GoalStore(Path(state_dir) / 'resonance.sqlite3')
note = Path(brain) / 'Docs' / 'a.md'
FRAME = {
    'understanding': 'Ghi chú',
    'criteria': [
        {
            'id': 'c1',
            'description': 'Có ghi chú',
            'evaluator': 'artifact_contract',
            'params': {'path': 'Docs/a.md'},
        },
        {'id': 'c2', 'description': 'Anh duyệt', 'evaluator': 'human_confirmation', 'params': {}},
    ],
    'constraints': [],
    'guards': [],
    'mode': 'achieve',
    'stage': 'delivery',
}
intent = store.add_intent(AGENT, 's', 1, 'Viết giúp anh ghi chú')
goal, _ = store.create(AGENT, intent['id'], FRAME, 'k1', session_id='s', budget_calls=50)
note.parent.mkdir()
note.write_text('# Ghi chú\n', encoding='utf-8')


def fill_actions(revision):
    """30 actions: every third is a publish, every fourth failed."""
    for i in range(30):
        kind = 'publish' if i % 3 == 0 else 'work'
        action = store.begin_action(AGENT, goal.id, revision, kind, lease_until=time.time() + 60)
        failed = i % 4 == 0
        store.finish_action(
            AGENT,
            action['id'],
            'failed' if failed else 'succeeded',
            {'output_ref': str(note), 'error_code': 'x' if failed else ''},
        )


def fill_assessments(revision):
    """60 assessments; every fifth carries no criterion results at all."""
    for i in range(60):
        results = []
        if i % 5:
            verdict = 'met' if i % 2 else 'not_met'
            results = [{'id': 'c1', 'verdict': verdict, 'reason': f'lần {i}'}]
        store.add_assessment(
            AGENT,
            {
                'goal_id': goal.id,
                'revision': revision,
                'verdict': 'unknown',
                'evaluated_at': i,
                'criterion_results': results,
            },
        )


# A long history: revision 1 then 2, mixed actions, assessments with and without results, trials.
for revision in (1, 2):
    if revision == 2:
        goal = store.revise(AGENT, goal.id, 1, FRAME, 'sửa')
    fill_actions(revision)
    fill_assessments(revision)
for i in range(5):
    store.begin_experiment(AGENT, goal.id, 2, 'work.v1', 'work.checklist.v1', 1, 50, {'i': i})


def full_history_view(st, principal, goal_id):
    """The old way: read every row, then pick and cut in Python."""
    current = st.get(principal, goal_id)
    latest_graded = None
    for row in reversed(st.assessments(principal, goal_id)):
        if row.get('revision') == current.revision and row.get('criterion_results'):
            latest_graded = row
            break
    actions = st.actions(principal, goal_id)
    latest_output = None
    for row in reversed(actions):
        if (
            row['kind'] == 'work'
            and row['status'] == 'succeeded'
            and row['revision'] == current.revision
        ):
            latest_output = row
            break
    graded = (latest_graded or {}).get('criterion_results') or []
    return {
        'results': {row.get('id'): row for row in graded},
        'out_id': (latest_output or {}).get('id'),
        'timeline': [
            (a['kind'], a['status'], a['revision'], a['created_at']) for a in actions[-8:]
        ],
        'experiments': [e['id'] for e in st.experiments(principal, goal_id)[:3]],
    }


expected = full_history_view(store, OWNER, goal.id)
view = R.goal_view(store, OWNER, goal.id, brain)
c1_view = next(c for c in view['criteria'] if c['id'] == 'c1')
check(
    '1 the host-checked criterion uses the newest assessment with results of this revision',
    c1_view['reason'] == expected['results']['c1']['reason'],
)
check(
    '1 timeline: exactly the last 8 actions, in order',
    [(row['kind'], row['status'], row['revision'], row['at']) for row in view['timeline']]
    == expected['timeline'],
)
check(
    '1 trials: exactly the 3 newest',
    [e['id'] for e in view['experiments']] == expected['experiments'],
)
latest = store.latest_action(OWNER, goal.id, 'work', status='succeeded', revision=goal.revision)
check('1 newest work pass of the revision matches', latest['id'] == expected['out_id'])
check(
    '1 artifact_ref is the hash of the current file bytes (same formula as before)',
    view['artifact_ref'] == R._sha(note.read_bytes()),
)
check(
    '1 recent_actions equals actions()[-8:]',
    [row['id'] for row in store.recent_actions(OWNER, goal.id, 8)]
    == [row['id'] for row in store.actions(OWNER, goal.id)[-8:]],
)
check(
    '1 last_assessment_with_results: None while a revision has no graded assessment',
    store.last_assessment_with_results(OWNER, goal.id, 99) is None,
)
check(
    '1 bounded reads still filter by brain',
    store.latest_action(STRANGER, goal.id, 'work') is None
    and store.recent_actions(STRANGER, goal.id, 8) == [],
)

# Part 2: the card API keeps the event loop free.
import main  # noqa: E402
import httpx  # noqa: E402

real_goal_view = R.goal_view


def blocking_goal_view(*args, **kwargs):
    # Stands in for a slow SQLite read or file hash: it blocks whichever thread runs it.
    time.sleep(0.2)
    return {'goal_id': 'g_x', 'revision': 1}


R.goal_view = blocking_goal_view


async def measure_concurrency():
    lateness = []

    async def ticking_timer():
        for _ in range(10):
            started = time.perf_counter()
            await asyncio.sleep(0.01)
            lateness.append(time.perf_counter() - started - 0.01)

    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1:8080') as client:
        timer_task = asyncio.create_task(ticking_timer())
        started = time.perf_counter()
        requests = [client.get('/goals/g_x', params={'brain': brain}) for _ in range(5)]
        responses = await asyncio.gather(*requests)
        elapsed = time.perf_counter() - started
        await timer_task
    return responses, lateness, elapsed


responses, lateness, elapsed = asyncio.run(measure_concurrency())
R.goal_view = real_goal_view
check(
    '2 GET /goals/{id} runs goal_view in a worker thread: answers 200',
    all(resp.status_code == 200 for resp in responses),
    [resp.status_code for resp in responses],
)
check(
    '2 a 10 ms timer keeps time while 5 GETs each block 0.2 s (worst delay under 0.1 s)',
    max(lateness) < 0.1,
    round(max(lateness), 3),
)
check(
    '2 the five GETs run side by side (total under 0.8 s, not 1 s queued on the event loop)',
    elapsed < 0.8,
    round(elapsed, 3),
)

# Part 3: Server-Timing.
from fastapi.testclient import TestClient  # noqa: E402

health = TestClient(main.app, base_url='http://127.0.0.1:8080').get('/health')
timing_header = health.headers.get('server-timing', '')
check(
    '3 the response carries Server-Timing: app;dur=<ms>',
    timing_header.startswith('app;dur='),
    timing_header,
)

if failures:
    print(f'\n{len(failures)} FAIL:', failures)
    sys.exit(1)
print('\nOK')
