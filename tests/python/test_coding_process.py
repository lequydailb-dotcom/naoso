"""The API engines' terminal can run jobs in the background: start, look, wait, stop, tidy up.

    python tests/run.py coding_process

A dev server or a long build does not fit in the foreground of one chat turn, so:
  - stop takes down the ENTIRE process group, because a dev server starts children and killing
    just the parent leaves orphans running;
  - a session may own only a capped number of background jobs;
  - removing a session stops every one of its jobs and deletes its state folder;
  - a session cannot list or stop the jobs of a different session.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from time import sleep

STATE_DIR = tempfile.mkdtemp(prefix='naota-process-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR

import coding_terminal as ct  # noqa: E402

misses = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        misses.append(label)


def handle_of(reply):
    """The proc_... handle named somewhere in a tool reply."""
    for junk in ',(':
        reply = reply.replace(junk, ' ')
    return [token for token in reply.split() if token.startswith('proc_')][0]


def alive(pid):
    with suppress(OSError):
        os.kill(pid, 0)
        return True
    return False


def settle():
    """Give the shell half a second to start or reap its children."""
    sleep(0.5)


def stat_fields(pid_dir):
    """Fields after "(comm) " in /proc/<pid>/stat, or None when the process is gone."""
    with suppress(OSError):
        raw = (pid_dir / 'stat').read_text()
        return raw[raw.rindex(')') + 2 :].split()
    return None


def group_still_running(pgid):
    """PIDs of group `pgid` that are still running, per /proc; None when there is no /proc.

    Zombies do not count: in a container init may never reap orphans, but a zombie is already
    dead."""
    proc_dir = Path('/proc')
    if not proc_dir.is_dir():
        return None
    found = []
    for pid_dir in proc_dir.iterdir():
        fields = stat_fields(pid_dir) if pid_dir.name.isdigit() else None
        if fields is None:
            continue
        # The first field is the state and the third is the group id.
        state, _ppid, group, *_rest = fields
        if state != 'Z' and int(group) == pgid:
            found.append(int(pid_dir.name))
    return found


if os.name == 'nt' or not ct._git_bash():
    print('bỏ qua: tiến trình nền thật cần bash (Windows CI)')
    print('OK - test_coding_process: bỏ qua trên máy không có bash')
    sys.exit(0)

project = Path(STATE_DIR) / 'du-an'
project.mkdir(parents=True)
roots = [str(project.resolve())]


def start(command, session):
    return ct.chay_nen(command, session, roots)


# Start a short job, wait for it and read its log.
first = start('for i in 1 2 3; do echo nhip $i; sleep 0.2; done', 's1')
check('chạy nền trả về mã proc_', 'proc_' in first and 'naota_process' in first)
ticker = handle_of(first)
waited = ct.quan_ly('wait', 's1', ticker, timeout=10)
check('wait chờ tới khi xong rồi báo mã thoát', 'đã xong (exit=0)' in waited and 'nhip 3' in waited)
tail = ct.quan_ly('log', 's1', ticker, limit=2)
check('log trả N dòng cuối', 'nhip 3' in tail and 'nhip 1' not in tail)
window = ct.quan_ly('log', 's1', ticker, offset=1, limit=1)
check('log tính cả offset', 'nhip 2' in window and 'nhip 3' not in window)
check('gõ phần đầu duy nhất của mã vẫn được', 'đã xong' in ct.quan_ly('poll', 's1', ticker[:10]))

# Stop brings down the whole group.
family = handle_of(start('sleep 300 & sleep 300 & wait', 's1'))
settle()
leader_pid = ct._NEN[family].p.pid
check('kill báo đã dừng', ct.quan_ly('kill', 's1', family).startswith('Đã dừng'))
settle()
left = group_still_running(leader_pid)
check('kill dừng cả nhóm, không sót tiến trình mồ côi', not left)

# Sessions stay apart.
foreign = handle_of(start('sleep 300', 's2'))
check('phiên khác không thấy tiến trình này', foreign not in ct.quan_ly('list', 's1'))
check('phiên khác không dừng được nó', ct.quan_ly('kill', 's1', foreign).startswith('ERROR'))
check('hành động lạ thì báo lỗi rõ', ct.quan_ly('abc', 's2', foreign).startswith('ERROR'))

# Cap per session.
cap_before, ct.NEN_MOI_PHIEN = ct.NEN_MOI_PHIEN, 2
start('sleep 300', 's3')
start('sleep 300', 's3')
check(
    'vượt trần số tiến trình của phiên thì bị từ chối', start('sleep 300', 's3').startswith('ERROR')
)
ct.NEN_MOI_PHIEN = cap_before
check('rào lệnh cứng cũng áp cho chạy nền', start('sudo sleep 1', 's3').startswith('ERROR'))

# Removing a session cleans up.
gone = ('s2', 's3')
pids = [job.p.pid for job in ct._NEN.values() if job.sid in gone]
for sid in gone:
    ct.don_phien(sid)
settle()
check('xoá phiên thì mọi tiến trình nền của nó dừng', all(not alive(pid) for pid in pids))
check('xoá phiên thì thư mục trạng thái mất', not (ct.THU_MUC / 's2').exists())
check('xoá phiên thì sổ đăng ký không còn nó', all(job.sid not in gone for job in ct._NEN.values()))

print()
if misses:
    print(f'THẤT BẠI {len(misses)}: {misses}')
    sys.exit(1)
print('OK - test_coding_process: tất cả pass')
