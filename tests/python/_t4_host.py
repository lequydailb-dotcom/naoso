"""Real host for the T4 tests: `main.app` behind a TestClient, with a temp state folder and brain,
and FAKE engines wherever a model could be called.

The real-engine guards come from tools/team_adaptive_bench.py (`install_guards`). Each of these
raises immediately if it is used for real: the Resonance engine, the judge engine
(`_agent_judge_ask`, held back in `Judge` by `NAOTA_NO_REAL_JUDGE_ENGINE`; fakes carry
`agent_judge.mark_test_fake`), the tick's sweep engine, the team-turn engine
(`NAOTA_NO_REAL_REVIEW_ENGINE`) and the text-only engine sandbox.

The leading underscore means it is a helper, not a test of its own.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

# Everything below must be in place before main is imported.
os.environ.update(
    {
        'NAOTA_STATE_DIR': tempfile.mkdtemp(prefix='naota-t4-host-'),
        'NAOTA_NO_REAL_JUDGE_ENGINE': '1',
        'NAOTA_NO_REAL_REVIEW_ENGINE': '1',
        'NAOTA_NO_REAL_TEAM_ENGINE': '1',
        'NAOTA_PULSE_TICK_PAUSED': '1',
        'NAOTA_RESONANCE_TICK_PAUSED': '1',
    }
)
os.environ.pop('NAOTA_RESONANCE_CALL_CEILING', None)

BR = Path(tempfile.mkdtemp(prefix='naota-t4-host-brain-'))
SLUGS = ('lan', 'minh', 'hoa', 'tuan')


def _write_agent_profiles(brain: Path) -> None:
    folder = brain / 'agents'
    folder.mkdir()
    for member in SLUGS:
        title = member.capitalize()
        profile = f'---\nname: {title}\nrole: Thành viên phụ trách {member}\n---\nBạn là {title}.\n'
        (folder / f'{member}.md').write_text(profile, encoding='utf-8', newline='\n')


_write_agent_profiles(BR)

sys.path.insert(0, str(Path(ROOT) / 'tools'))
import main  # noqa: E402
import team_adaptive_bench as bench_mod  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

fakes = bench_mod.install_guards(main)
api = main._TEAM_API
sent = []
spawned_jobs = []


async def _publish(ev):
    sent.append(ev)


# Capture what the host would broadcast or schedule, so the tests decide when background work runs.
main._CHAT_RUNTIME.publish = _publish
api.deps.spawn = spawned_jobs.append
api.deps.notify = lambda session_id, text: None
c = TestClient(main.app, base_url='http://127.0.0.1:8080')
Q = f'?brain={BR}'
fails: list = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:500]}' if extra and not cond else ''
    print(f'{"ok  " if cond else "FAIL"} {name}{detail}')
    if not cond:
        fails.append(name)


def drain(tolerate=False):
    """Run every captured background job, including jobs those jobs spawn, then wait for the
    runner's own jobs. With `tolerate`, a failing job (say, a send on a closed websocket) is
    swallowed the way an event loop treats a background task, and its error is returned."""
    swallowed = []

    async def run_all():
        api.runner()._bind_loop()
        for _round in range(50):
            while spawned_jobs:
                captured = spawned_jobs.pop(0)
                if not asyncio.iscoroutine(captured):
                    continue
                try:
                    await captured
                except Exception as error:  # noqa: BLE001
                    if not tolerate:
                        raise
                    swallowed.append(error)
            await api.runner().wait_jobs()
            if not spawned_jobs:
                break

    asyncio.run(run_all())
    return swallowed


def dispatch():
    asyncio.run(api.runner().dispatch_once(wait=True))
    drain()


def new_team(name, members=('lan', 'minh', 'hoa'), leader='lan'):
    """Create a team through the API and lift its daily turn cap. Returns (team, slug -> key)."""
    body = {'name': name, 'members': list(members), 'leader_slug': leader}
    resp = c.post(f'/teams{Q}', json=body)
    assert resp.status_code == 200, resp.text
    team = resp.json()['team']
    c.post(f'/teams/{team["team_id"]}/caps{Q}', json={'caps': {'daily_turns': 1000}})
    keys = {member['slug']: member['agent_key'] for member in team['members']}
    return team, keys


def discard_spawned():
    """Throw captured jobs away unrun, for tests that need a job (a scheduler wake-up, say) to
    stay queued."""
    while spawned_jobs:
        captured = spawned_jobs.pop(0)
        if asyncio.iscoroutine(captured):
            captured.close()


def send(team_id, text, mentions=(), as_job=False, cm=None, run=True):
    """Post an owner message through the route. With `run=False` the background work is dropped:
    team work stays queued and no replies have run."""
    message = {
        'text': text,
        'mentions': list(mentions),
        'as_job': as_job,
        'client_msg_id': cm or f'cm-{len(sent)}-{text[:10]}',
    }
    resp = c.post(f'/teams/{team_id}/messages{Q}', json=message)
    assert resp.status_code == 200, resp.text
    settle_background = drain if run else discard_spawned
    settle_background()
    return resp.json()


def toggle_auto(slug, on):
    resp = c.post(f'/resonance/agents/toggle{Q}', json={'slug': slug, 'enabled': bool(on)})
    assert resp.status_code == 200, resp.text
    return resp.json()


def guards_ok():
    """The guards are untouched AND nothing tried to build a real engine (every attempt counts)."""
    broken = bench_mod.guards_hold(main)
    return not broken and not bench_mod.REAL_ATTEMPTS


def finish():
    check(
        'không engine thật nào được dựng hay gọi (chốt còn nguyên)',
        guards_ok(),
        (bench_mod.guards_hold(main), len(bench_mod.REAL_ATTEMPTS)),
    )
    print(f'\n{len(fails)} FAIL' if fails else '\nOK')
    raise SystemExit(1 if fails else 0)
