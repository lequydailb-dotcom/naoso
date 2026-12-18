"""Background processes of the API engines' terminal: start, inspect, wait, stop, clean up.

    python tests/run.py coding_process

A dev server or a long build cannot sit in the foreground of a single chat turn, so these rules
must hold:
  - Stopping kills the WHOLE process group (dev servers spawn children; killing only the parent
    leaves orphans behind).
  - Each session has a cap on how many background processes it may own.
  - Deleting a session takes all its background processes down and removes its state folder.
  - One session can neither see nor stop the processes of another.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
import time
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-process-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR

import coding_terminal as ct  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def process_id_in(reply):
    """Pull the proc_... handle out of a tool reply."""
    words = reply.replace(',', ' ').replace('(', ' ').split()
    return next(word for word in words if word.startswith('proc_'))


def is_alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def running_members(pgid):
    """PIDs still RUNNING in process group `pgid`, read from /proc.

    Zombies are skipped: inside a container init does not always reap orphans, yet a zombie has
    already died. Returns None on a machine without /proc."""
    proc_root = Path('/proc')
    if not proc_root.is_dir():
        return None
    members = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat_line = (entry / 'stat').read_text()
        except OSError:
            continue
        # Fields after "(comm) ": state is [0], pgrp is [2].
        fields = stat_line[stat_line.rindex(')') + 2 :].split()
        if int(fields[2]) == pgid and fields[0] != 'Z':
            members.append(int(entry.name))
    return members


if os.name == 'nt' or not ct._git_bash():
    print('bỏ qua: tiến trình nền thật cần bash (Windows CI)')
    print('OK - test_coding_process: bỏ qua trên máy không có bash')
    sys.exit(0)

workspace = Path(STATE_DIR) / 'du-an'
workspace.mkdir(parents=True)
allowed_roots = [str(workspace.resolve())]

# 1. Start one, wait for it, read its log.
reply = ct.chay_nen('for i in 1 2 3; do echo nhip $i; sleep 0.2; done', 's1', allowed_roots)
check(
    'starting in the background returns a proc_ handle',
    'proc_' in reply and 'naota_process' in reply,
)
counter_proc = process_id_in(reply)
reply = ct.quan_ly('wait', 's1', counter_proc, timeout=10)
check(
    'wait blocks until done and reports the exit code',
    'đã xong (exit=0)' in reply and 'nhip 3' in reply,
)
reply = ct.quan_ly('log', 's1', counter_proc, limit=2)
check('log returns the last N lines', 'nhip 3' in reply and 'nhip 1' not in reply)
reply = ct.quan_ly('log', 's1', counter_proc, offset=1, limit=1)
check('log honours offset', 'nhip 2' in reply and 'nhip 3' not in reply)
check(
    'a unique prefix of the handle is accepted',
    'đã xong' in ct.quan_ly('poll', 's1', counter_proc[:10]),
)

# 2. Stopping takes down the whole group.
group_proc = process_id_in(ct.chay_nen('sleep 300 & sleep 300 & wait', 's1', allowed_roots))
time.sleep(0.5)
group_leader = ct._NEN[group_proc].p.pid
reply = ct.quan_ly('kill', 's1', group_proc)
check('kill reports it stopped', reply.startswith('Đã dừng'))
time.sleep(0.5)
survivors = running_members(group_leader)
check('kill ends the whole group, leaving no orphans', survivors is None or survivors == [])

# 3. Sessions are isolated from each other.
other_proc = process_id_in(ct.chay_nen('sleep 300', 's2', allowed_roots))
check('another session does not see the process', other_proc not in ct.quan_ly('list', 's1'))
check('another session cannot stop it', ct.quan_ly('kill', 's1', other_proc).startswith('ERROR'))
check(
    'an unknown action is reported clearly', ct.quan_ly('abc', 's2', other_proc).startswith('ERROR')
)

# 4. Per-session cap.
saved_cap = ct.NEN_MOI_PHIEN
ct.NEN_MOI_PHIEN = 2
for _ in range(2):
    ct.chay_nen('sleep 300', 's3', allowed_roots)
check(
    'a start beyond the per-session cap is refused',
    ct.chay_nen('sleep 300', 's3', allowed_roots).startswith('ERROR'),
)
ct.NEN_MOI_PHIEN = saved_cap
check(
    'the hard command fence applies to background runs too',
    ct.chay_nen('sudo sleep 1', 's3', allowed_roots).startswith('ERROR'),
)

# 5. Deleting a session cleans up after it.
doomed_pids = [job.p.pid for job in ct._NEN.values() if job.sid in ('s2', 's3')]
for session in ('s2', 's3'):
    ct.don_phien(session)
time.sleep(0.5)
check(
    'deleting a session kills all its background processes',
    not any(is_alive(pid) for pid in doomed_pids),
)
check('deleting a session removes its state folder', not (ct.THU_MUC / 's2').exists())
check(
    'deleting a session drops it from the registry',
    not any(job.sid in ('s2', 's3') for job in ct._NEN.values()),
)

print()
if failures:
    print(f'THẤT BẠI {len(failures)}: {failures}')
    sys.exit(1)
print('OK - test_coding_process: tất cả pass')
