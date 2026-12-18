"""A background job past its watch time can still be stopped, and never reads "still running" once it
is gone.

After TRAN_THEO_DOI the watcher marks a job `bo_theo_doi` and stops watching it while the process
keeps running (a dev server never exits by itself). Before the fix `huy` only acted on `run` jobs,
so `naota_job op=cancel` answered "no such running job" for a process that was still alive, and
`op=list` kept saying "still running" after the group had died. Real processes, as in
test_tien_trinh_nen.py.

    python tests/run.py background_job_watch_timeout"""

import os
import sys
import tempfile
import time

from _paths import ROOT, SERVER  # noqa: E402,F401

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ttn-timeout-')
import subprocess  # noqa: E402

import tien_trinh_nen as bg_mod  # noqa: E402

failed = []


def record(label, passed, detail=''):
    print(
        ('ok   ' if passed else 'FAIL ')
        + label
        + (f'  [{detail}]' if detail and not passed else '')
    )
    if not passed:
        failed.append(label)


if os.name == 'nt':
    print('SKIP: Windows has no process groups, every function is a no-op.')
    sys.exit(0)

WORK_DIR = tempfile.mkdtemp(prefix='naota-ttn-timeout-wd-')


# Fake CLI engine: has its own session, starts `cmdline` in the background, then exits.
def engine_leaves(cmdline: str) -> int:
    proc = subprocess.Popen(
        ['sh', '-c', '(' + cmdline + ') &\nexit 0'],
        cwd=WORK_DIR,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    proc.wait()
    return proc.pid


def adopt_job(tag: str, chat: str, cmdline: str) -> dict:
    bg_mod.ghi_nhom(tag, engine_leaves(cmdline))
    adopted = bg_mod.nhan_nuoi_theo_tag(tag, WORK_DIR, chat)
    return adopted[0] if adopted else {}


def run_timeout(job: dict) -> list:
    return bg_mod.kiem_mot_luot(now=float(job['bat_dau']) + bg_mod.TRAN_THEO_DOI + 1)


def wait_group_dead(pgid: int, secs: float = 3.0) -> bool:
    deadline = time.time() + secs
    while time.time() < deadline:
        if not bg_mod.nhom_con_song(pgid):
            return True
        time.sleep(0.1)
    return False


# Case 1: past the watch time the job can still be stopped, and the stop is reported.
job = adopt_job('chat:svc:1', 'web:svc', 'sleep 60')
record('the left-behind process is adopted', bool(job), job)
timed_out = run_timeout(job)
record(
    'past the watch time the job is unwatched once',
    len(timed_out) == 1 and timed_out[0]['trang_thai'] == 'bo_theo_doi',
    timed_out,
)
record('the group is still alive', bg_mod.nhom_con_song(job['pgid']))
cancel_result = bg_mod.huy(job['id'])
record('stop still works on a job past its watch time', bool(cancel_result), cancel_result)
record('the group is really stopped', wait_group_dead(job['pgid']))
timed_out = bg_mod.kiem_mot_luot()
record(
    'the stop is reported once as cancelled',
    len(timed_out) == 1 and timed_out[0]['trang_thai'] == 'huy',
    timed_out,
)
record('nothing is left running', bg_mod.dang_chay('web:svc') == [])


# Case 2: a group that is gone after the watch time no longer reads as still running.
job = adopt_job('chat:gone:1', 'web:gone', 'sleep 60')
run_timeout(job)
os.killpg(job['pgid'], 9)
record('group killed outside Naota', wait_group_dead(job['pgid']))
states = {job_row['id']: job_row['trang_thai'] for job_row in bg_mod.gan_day('web:gone')}
record('the recent list marks it gone, not still running', states.get(job['id']) == 'gone', states)
record('stopping a gone job answers None', bg_mod.huy(job['id']) is None)


# Case 3: a live pgid that is no longer the watched group (the number was reused) is never stopped.
job = adopt_job('chat:reuse:1', 'web:reuse', 'sleep 60')
run_timeout(job)
bg_mod._VIEC[job['id']]['ids'] = ['1:0']
record('a group that is not ours is not stopped', bg_mod.huy(job['id']) is None)
record('that group keeps running', bg_mod.nhom_con_song(job['pgid']))
os.killpg(job['pgid'], 9)


# Case 3b: without /proc (macOS) the fingerprint has no start time, so a reused pgid's leader would
# match on pid alone; stopping must still be refused.
job = adopt_job('chat:mac:1', 'web:mac', 'sleep 60')
run_timeout(job)
_orig_members = bg_mod._thanh_vien
bg_mod._thanh_vien = lambda pgid: [dict(m, start='') for m in _orig_members(pgid)]
bg_mod._VIEC[job['id']]['ids'] = bg_mod._member_ids(bg_mod._thanh_vien(job['pgid']))
try:
    record(
        'a pid-only fingerprint is not enough to stop',
        bg_mod.huy(job['id']) is None and bg_mod.nhom_con_song(job['pgid']),
    )
finally:
    bg_mod._thanh_vien = _orig_members
os.killpg(job['pgid'], 9)
wait_group_dead(job['pgid'])


# Case 4: a job unwatched before the fingerprint existed is never stopped blindly, and never reported
# as gone while it is alive.
job = adopt_job('chat:old:1', 'web:old', 'sleep 60')
run_timeout(job)
bg_mod._VIEC[job['id']].pop('ids', None)
record(
    'an old record without a fingerprint is not stopped',
    bg_mod.huy(job['id']) is None and bg_mod.nhom_con_song(job['pgid']),
)
states = {job_row['id']: job_row['trang_thai'] for job_row in bg_mod.gan_day('web:old')}
record(
    'an old record whose group lives is not called gone',
    states.get(job['id']) == 'bo_theo_doi',
    states,
)
os.killpg(job['pgid'], 9)
wait_group_dead(job['pgid'])
states = {job_row['id']: job_row['trang_thai'] for job_row in bg_mod.gan_day('web:old')}
record('an old record whose group died is called gone', states.get(job['id']) == 'gone', states)

if failed:
    raise SystemExit(f'\nFAIL - test_background_job_watch_timeout: {len(failed)} failed')
print('\nOK - test_background_job_watch_timeout: all pass')
