"""Saving new acceptance criteria on a Team job left the recheck parked in acceptance_checking.

    python tests/run.py team_spawn_worker_798

Why it broke: route bodies execute on a worker thread (`TeamApi.io` goes through run_io). The
`PUT /teams/{id}/tasks/{task}/acceptance` body queued its recheck with
`api._spawn(api.runner().recheck(task_id))`, and `_spawn` relied on `asyncio.ensure_future`,
which wants an event loop on the thread that CALLS it. From the worker thread that raised
"RuntimeError: There is no current event loop in thread 'asyncio_0'" after the job had already
switched to acceptance_checking, so nothing ever moved it on. `_spawn` now forwards work from a
worker thread to the main loop, and this test calls it through `io` exactly like the route.
"""

from _paths import SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile
import threading

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-team-spawn-798-'))

import team_api  # noqa: E402

failures = []


def check(name, cond, extra=None):
    detail = '' if cond or extra is None else f'  {extra}'
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


def bare_team_api():
    """A TeamApi whose stores and lookups are all empty stubs: only scheduling is exercised."""
    deps = team_api.TeamApiDeps(
        brain_key=str,
        session_store=lambda: None,
        task_store=lambda: None,
        resonance_store=lambda: None,
        agents_meta=lambda root: [],
        agent_info=lambda root, key: None,
        engine_for=lambda *a: None,
    )
    return team_api.TeamApi(deps)


async def schedule_from_route_body():
    api = bare_team_api()
    recheck_ran = asyncio.Event()

    async def fake_recheck():
        recheck_ran.set()

    def route_body():
        # Mirrors what teams_acceptance_put does inside `io`.
        api._spawn(fake_recheck())
        return {'ok': True}

    reply = await api.io(route_body)
    try:
        await asyncio.wait_for(recheck_ran.wait(), 2)
    except asyncio.TimeoutError:
        pass
    await asyncio.sleep(0)
    return reply, recheck_ran.is_set(), len(api._bg)


async def schedule_on_loop_thread():
    api = bare_team_api()
    api._loop = asyncio.get_running_loop()
    api._loop_thread = threading.get_ident()
    job_ran = asyncio.Event()

    async def job():
        job_ran.set()

    api._spawn(job())
    await asyncio.wait_for(job_ran.wait(), 2)
    return job_ran.is_set()


reply, recheck_ran, still_held = asyncio.run(schedule_from_route_body())
check(
    'a recheck queued from a route body (worker thread) actually runs',
    reply == {'ok': True} and recheck_ran,
    (reply, recheck_ran),
)
check('a finished background job is no longer held', still_held == 0, still_held)
check(
    'queuing from the loop thread itself behaves as it always did',
    asyncio.run(schedule_on_loop_thread()),
)

source = (SERVER / 'team_api.py').read_text(encoding='utf-8')
route_start = source.index('async def teams_acceptance_put(')
route_end = source.index('async def teams_acceptance_decide(')
acceptance_route = source[route_start:route_end]
check(
    'the acceptance route still queues the recheck from inside its io body',
    'api._spawn(api.runner().recheck(task_id))' in acceptance_route
    and 'return await _in_job(team_id, task_id, brain, set_criteria)' in acceptance_route
    and 'return api.io(body)' in source,
)
check(
    '_spawn forwards work from another thread to the main loop',
    'loop.call_soon_threadsafe(self._spawn, value)' in source,
)

if failures:
    raise SystemExit(f'{len(failures)} FAIL')
print('\nPASS - test_team_spawn_worker_798')
