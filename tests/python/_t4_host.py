"""A real host for the T4 tests: `main.app` through TestClient with a temporary state and brain, and
FAKE engines for every call that could reach a model.

The guards against real engines are shared with tools/team_adaptive_bench.py (`install_guards`).
The Resonance engine, the judge engine (`_agent_judge_ask`, guarded by `NAOTA_NO_REAL_JUDGE_ENGINE`
in `Judge`, fakes are marked with `agent_judge.mark_test_fake`), the sweep engine of the tick, the
team-turn engine (`NAOTA_NO_REAL_REVIEW_ENGINE`) and the text-only engine sandbox all raise at
once if something calls them for real.

Not a test file (the name starts with `_`)."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-t4-host-')
os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
os.environ['NAOTA_NO_REAL_REVIEW_ENGINE'] = '1'
os.environ['NAOTA_NO_REAL_TEAM_ENGINE'] = '1'
os.environ['NAOTA_PULSE_TICK_PAUSED'] = '1'
os.environ['NAOTA_RESONANCE_TICK_PAUSED'] = '1'
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)
BR = Path(tempfile.mkdtemp(prefix='naota-t4-host-brain-'))
(BR / 'agents').mkdir()
SLUGS = ('lan', 'minh', 'hoa', 'tuan')
for _agent_slug in SLUGS:
    (BR / 'agents' / f'{_agent_slug}.md').write_text(
        f'---\nname: {_agent_slug.capitalize()}\nrole: Thành viên phụ trách {_agent_slug}\n---\nBạn là {_agent_slug.capitalize()}.\n',
        encoding='utf-8',
        newline='\n',
    )

sys.path.insert(0, str(Path(ROOT) / 'tools'))
import main  # noqa: E402
import team_adaptive_bench as bench_mod  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

fakes = bench_mod.install_guards(main)
api = main._TEAM_API
sent, spawned_jobs = [], []


async def _publish(ev):
    sent.append(ev)


main._CHAT_RUNTIME.publish = _publish
api.deps.spawn = spawned_jobs.append
api.deps.notify = lambda session_id, text: None
c = TestClient(main.app, base_url='http://127.0.0.1:8080')
Q = f'?brain={BR}'
fails: list = []


def check(name, cond, extra=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (f'  {str(extra)[:500]}' if extra and not cond else '')
    )
    if not cond:
        fails.append(name)


# Runs all gathered background work, including work spawned by background work, then waits for the
# runner's own jobs. With `tolerate`, an error in one job (for example sending to a closed
# websocket) is swallowed the way a real event loop treats a background task; the errors are returned.
def drain(tolerate=False):
    collected_errors = []

    async def go():
        api.runner()._bind_loop()
        for _ in range(50):
            while spawned_jobs:
                queued_job = spawned_jobs.pop(0)
                if asyncio.iscoroutine(queued_job):
                    try:
                        await queued_job
                    except Exception as ex:  # noqa: BLE001
                        if not tolerate:
                            raise
                        collected_errors.append(ex)
            await api.runner().wait_jobs()
            if not spawned_jobs:
                break

    asyncio.run(go())
    return collected_errors


def dispatch():
    asyncio.run(api.runner().dispatch_once(wait=True))
    drain()


def new_team(name, members=('lan', 'minh', 'hoa'), leader='lan'):
    resp = c.post(
        f'/teams{Q}', json={'name': name, 'members': list(members), 'leader_slug': leader}
    )
    assert resp.status_code == 200, resp.text
    team = resp.json()['team']
    c.post(f"/teams/{team['team_id']}/caps{Q}", json={'caps': {'daily_turns': 1000}})
    return team, {member['slug']: member['agent_key'] for member in team['members']}


# Drops gathered background work without running it, for tests that want a job to stay queued
# (for example a wake-up of the scheduler).
def discard_spawned():
    while spawned_jobs:
        queued_job = spawned_jobs.pop(0)
        if asyncio.iscoroutine(queued_job):
            queued_job.close()


# Owner sends a message through the route. `run=False` skips background work: team work stays in the
# queue and the replies have not run.
def send(team_id, text, mentions=(), as_job=False, cm=None, run=True):
    resp = c.post(
        f'/teams/{team_id}/messages{Q}',
        json={
            'text': text,
            'mentions': list(mentions),
            'as_job': as_job,
            'client_msg_id': cm or f'cm-{len(sent)}-{text[:10]}',
        },
    )
    assert resp.status_code == 200, resp.text
    if run:
        drain()
    else:
        discard_spawned()
    return resp.json()


def toggle_auto(slug, on):
    resp = c.post(f'/resonance/agents/toggle{Q}', json={'slug': slug, 'enabled': bool(on)})
    assert resp.status_code == 200, resp.text
    return resp.json()


# True when the guards are still intact AND no path tried to build a real engine (the guard counts every call).
def guards_ok():
    return not bench_mod.guards_hold(main) and not bench_mod.REAL_ATTEMPTS


def finish():
    check(
        'không engine thật nào được dựng hay gọi (chốt còn nguyên)',
        guards_ok(),
        (bench_mod.guards_hold(main), len(bench_mod.REAL_ATTEMPTS)),
    )
    if fails:
        print(f'\n{len(fails)} FAIL')
        raise SystemExit(1)
    print('\nOK')
    raise SystemExit(0)
