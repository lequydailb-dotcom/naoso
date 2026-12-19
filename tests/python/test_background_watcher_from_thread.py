"""A background terminal job registered from a worker thread still gets watched.

    python tests/run.py background_watcher_from_thread

An API engine's `naota_terminal background=true` reaches `coding_terminal.chay_nen` through
`asyncio.to_thread` in the hub. `tien_trinh_nen.theo_doi_nhom` then registered the job but could
not start the watcher (no running loop in that thread), so the job stayed "running" forever and the
chat was never told it had finished, until the next server restart. This test runs that exact path
on a live loop with a real process group."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

_SCRATCH = tempfile.mkdtemp(prefix='naota-bgwatch-')
os.environ['NAOTA_STATE_DIR'] = _SCRATCH

import coding_terminal as term_mod  # noqa: E402
import tien_trinh_nen as bg_mod  # noqa: E402

_failures = []


def record(label, passed, detail=''):
    print(
        ('ok   ' if passed else 'FAIL ')
        + label
        + (f'  [{detail}]' if detail and not passed else '')
    )
    if not passed:
        _failures.append(label)


if os.name == 'nt' or not term_mod._git_bash():
    print('skip: process groups and a real bash are POSIX only')
    print('OK - test_background_watcher_from_thread: skipped')
    sys.exit(0)

bg_mod.NHIP_GIAY = 0.2
WORKSPACE = Path(_SCRATCH) / 'project'
WORKSPACE.mkdir(parents=True)
GRANTS = [str(WORKSPACE.resolve())]


def loop_watchers(event_loop):
    return [
        task
        for task in asyncio.all_tasks(event_loop)
        if getattr(task.get_coro(), '__name__', '') == '_watch_loop' and not task.done()
    ]


async def wait_until(passed, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if passed():
            return True
        await asyncio.sleep(0.05)
    return bool(passed())


async def main():
    event_loop = asyncio.get_running_loop()
    finished = []

    async def on_done(job):
        finished.append(job)

    bg_mod.dat_khi_xong(on_done)
    bg_mod.khoi_dong()
    record('startup remembers the server loop', getattr(bg_mod, '_server_loop', None) is event_loop)
    record('no job yet: no watcher', not loop_watchers(event_loop))

    # Case 1, the hub path: chay_nen in a worker thread, exactly like mcp_hub's _terminal.
    out = await asyncio.to_thread(
        term_mod.chay_nen,
        'sleep 0.6; echo done > out.txt',
        's1',
        GRANTS,
        '',
        str(WORKSPACE),
        'web:issue1392',
    )
    record('background command started', 'proc_' in out, out)
    jobs = bg_mod.dang_chay('web:issue1392')
    record('job registered in the registry', len(jobs) == 1, jobs)
    started = await wait_until(lambda: bool(loop_watchers(event_loop)), 3)
    record('watcher task starts on the server loop although the job came from a thread', started)
    record('exactly one watcher', len(loop_watchers(event_loop)) == 1, loop_watchers(event_loop))

    reaped = await wait_until(lambda: not bg_mod.dang_chay('web:issue1392') and bool(finished), 10)
    record('dead process group is reaped (job leaves the running list)', reaped, bg_mod.dang_chay())
    await asyncio.sleep(3 * bg_mod.NHIP_GIAY)
    mine_jobs = [job for job in finished if job.get('chat_id') == 'web:issue1392']
    record('completion callback fires exactly once', len(mine_jobs) == 1, mine_jobs)
    record(
        'reported as finished with the new file',
        bool(mine_jobs)
        and mine_jobs[0].get('trang_thai') == 'xong'
        and any(f.endswith('out.txt') for f in mine_jobs[0].get('file_moi') or []),
        mine_jobs,
    )
    stopped = await wait_until(lambda: not loop_watchers(event_loop), 3)
    record('watcher rests once nothing is running', stopped)

    # Case 2: several threads at once still start a single watcher.
    finished.clear()
    outs = await asyncio.gather(
        *[
            asyncio.to_thread(
                term_mod.chay_nen, 'sleep 0.5', f's{i}', GRANTS, '', str(WORKSPACE), f'web:many{i}'
            )
            for i in range(2, 5)
        ]
    )
    record('three background commands started', all('proc_' in o for o in outs), outs)
    await wait_until(lambda: bool(loop_watchers(event_loop)), 3)
    record(
        'concurrent registrations share one watcher',
        len(loop_watchers(event_loop)) == 1,
        loop_watchers(event_loop),
    )
    await wait_until(lambda: not bg_mod.dang_chay() and len(finished) >= 3, 10)
    job_ids = [job['id'] for job in finished]
    record(
        'each of them reported exactly once', len(job_ids) == 3 and len(set(job_ids)) == 3, job_ids
    )

    # Case 3: adopting on the loop itself (nhan_nuoi_theo_tag) still works.
    finished.clear()
    import subprocess

    p = subprocess.Popen(
        ['sh', '-c', '(sleep 0.5) &\nexit 0'],
        cwd=str(WORKSPACE),
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    p.wait()
    bg_mod.ghi_nhom('chat:adopt:1', p.pid)
    adopt_result = bg_mod.nhan_nuoi_theo_tag('chat:adopt:1', str(WORKSPACE), 'web:adopt')
    record('left-behind group adopted from the loop', len(adopt_result) == 1, adopt_result)
    record('watcher started directly on the loop', len(loop_watchers(event_loop)) == 1)
    await wait_until(lambda: bool(finished), 10)
    record(
        'adopted job reported once', [job['chat_id'] for job in finished] == ['web:adopt'], finished
    )
    return event_loop


event_loop = asyncio.run(main())


record(
    'the remembered loop is closed after the run',
    getattr(bg_mod, '_server_loop', None) is event_loop and event_loop.is_closed(),
)
errs = []


# Case 4, fail safe: the server loop is gone and a thread registers a job. It must not crash.
def from_thread():
    try:
        bg_mod._dam_bao_vong()
    except Exception as e:  # noqa: BLE001
        errs.append(e)


th = threading.Thread(target=from_thread)
th.start()
th.join()
record('closed loop: no crash from a worker thread', not errs, errs)
try:
    bg_mod._dam_bao_vong()
    ok = True
except Exception:  # noqa: BLE001
    ok = False
record('closed loop: no crash without any loop', ok)

src = (SERVER / 'tien_trinh_nen.py').read_text(encoding='utf-8')
record('hand-off to the server loop is thread safe', 'call_soon_threadsafe(_dam_bao_vong)' in src)

print()
if _failures:
    print(f'FAIL - test_background_watcher_from_thread: {len(_failures)}: {_failures}')
    sys.exit(1)
print('OK - test_background_watcher_from_thread: all pass')
