"""A background terminal job registered from a worker thread is still watched.

    python tests/run.py background_watcher_from_thread

An API engine's `naota_terminal background=true` reaches `coding_terminal.chay_nen` through the
hub's `asyncio.to_thread`. `tien_trinh_nen.theo_doi_nhom` then registered the job but could not
start the watcher (that thread has no running loop), so the job stayed "running" for good and the
chat never heard that it finished, not until the next server restart. This test walks that exact
path on a live loop with a real process group."""

from _paths import SERVER  # noqa: E402  (also puts server/ on sys.path)
import asyncio
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

scratch_dir = tempfile.mkdtemp(prefix='naota-bgwatch-')
os.environ['NAOTA_STATE_DIR'] = scratch_dir

import coding_terminal  # noqa: E402
import tien_trinh_nen as background_jobs  # noqa: E402

failed = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


if os.name == 'nt' or not coding_terminal._git_bash():
    print('skip: process groups and a real bash are POSIX only')
    print('OK - test_background_watcher_from_thread: skipped')
    sys.exit(0)

background_jobs.NHIP_GIAY = 0.2
project_dir = Path(scratch_dir) / 'project'
project_dir.mkdir(parents=True)
ALLOWED_ROOTS = [str(project_dir.resolve())]


def live_watchers(loop):
    """The `_watch_loop` tasks still running on `loop`."""
    return [
        task
        for task in asyncio.all_tasks(loop)
        if not task.done() and getattr(task.get_coro(), '__name__', '') == '_watch_loop'
    ]


async def eventually(condition, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.05)
    return bool(condition())


def start_in_background(command, session, chat_id):
    return asyncio.to_thread(
        coding_terminal.chay_nen, command, session, ALLOWED_ROOTS, '', str(project_dir), chat_id
    )


async def scenario():
    loop = asyncio.get_running_loop()
    reported = []

    async def on_finished(job):
        reported.append(job)

    background_jobs.dat_khi_xong(on_finished)
    background_jobs.khoi_dong()
    check(
        'startup remembers the server loop',
        getattr(background_jobs, '_server_loop', None) is loop,
    )
    check('no job yet: no watcher', not live_watchers(loop))

    # Case 1, the hub path: chay_nen on a worker thread, exactly as mcp_hub's _terminal does.
    chat = 'web:issue1392'
    started_text = await start_in_background('sleep 0.6; echo done > out.txt', 's1', chat)
    check('background command started', 'proc_' in started_text, started_text)
    running = background_jobs.dang_chay(chat)
    check('job registered in the registry', len(running) == 1, running)
    check(
        'watcher task starts on the server loop although the job came from a thread',
        await eventually(lambda: bool(live_watchers(loop)), 3),
    )
    check('exactly one watcher', len(live_watchers(loop)) == 1, live_watchers(loop))

    reaped = await eventually(lambda: not background_jobs.dang_chay(chat) and bool(reported), 10)
    check(
        'dead process group is reaped (job leaves the running list)',
        reaped,
        background_jobs.dang_chay(),
    )
    await asyncio.sleep(3 * background_jobs.NHIP_GIAY)
    for_this_chat = [job for job in reported if job.get('chat_id') == chat]
    check('completion callback fires exactly once', len(for_this_chat) == 1, for_this_chat)
    new_files = (for_this_chat[0].get('file_moi') or []) if for_this_chat else []
    check(
        'reported as finished with the new file',
        bool(for_this_chat)
        and for_this_chat[0].get('trang_thai') == 'xong'
        and any(name.endswith('out.txt') for name in new_files),
        for_this_chat,
    )
    check(
        'watcher rests once nothing is running',
        await eventually(lambda: not live_watchers(loop), 3),
    )

    # Case 2: several threads at the same time still end up with one watcher.
    reported.clear()
    started_texts = await asyncio.gather(
        *[start_in_background('sleep 0.5', f's{n}', f'web:many{n}') for n in range(2, 5)]
    )
    check(
        'three background commands started',
        all('proc_' in text for text in started_texts),
        started_texts,
    )
    await eventually(lambda: bool(live_watchers(loop)), 3)
    check(
        'concurrent registrations share one watcher',
        len(live_watchers(loop)) == 1,
        live_watchers(loop),
    )
    await eventually(lambda: not background_jobs.dang_chay() and len(reported) >= 3, 10)
    reported_ids = [job['id'] for job in reported]
    check(
        'each of them reported exactly once',
        len(reported_ids) == 3 and len(set(reported_ids)) == 3,
        reported_ids,
    )

    # Case 3: adopting on the loop itself (nhan_nuoi_theo_tag) keeps working.
    reported.clear()
    leader = subprocess.Popen(
        ['sh', '-c', '(sleep 0.5) &\nexit 0'],
        cwd=str(project_dir),
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    leader.wait()
    background_jobs.ghi_nhom('chat:adopt:1', leader.pid)
    adopted = background_jobs.nhan_nuoi_theo_tag('chat:adopt:1', str(project_dir), 'web:adopt')
    check('left-behind group adopted from the loop', len(adopted) == 1, adopted)
    check('watcher started directly on the loop', len(live_watchers(loop)) == 1)
    await eventually(lambda: bool(reported), 10)
    check(
        'adopted job reported once',
        [job['chat_id'] for job in reported] == ['web:adopt'],
        reported,
    )
    return loop


finished_loop = asyncio.run(scenario())
check(
    'the remembered loop is closed after the run',
    getattr(background_jobs, '_server_loop', None) is finished_loop and finished_loop.is_closed(),
)

# Case 4, failing safe: the server loop is gone and a thread registers a job. Nothing may crash.
thread_errors = []


def ensure_from_worker():
    try:
        background_jobs._dam_bao_vong()
    except Exception as exc:  # noqa: BLE001
        thread_errors.append(exc)


worker = threading.Thread(target=ensure_from_worker)
worker.start()
worker.join()
check('closed loop: no crash from a worker thread', not thread_errors, thread_errors)
try:
    background_jobs._dam_bao_vong()
except Exception:  # noqa: BLE001
    survived = False
else:
    survived = True
check('closed loop: no crash without any loop', survived)

module_source = (SERVER / 'tien_trinh_nen.py').read_text(encoding='utf-8')
check(
    'hand-off to the server loop is thread safe',
    'call_soon_threadsafe(_dam_bao_vong)' in module_source,
)

print()
if failed:
    print(f'FAIL - test_background_watcher_from_thread: {len(failed)}: {failed}')
    sys.exit(1)
print('OK - test_background_watcher_from_thread: all pass')
