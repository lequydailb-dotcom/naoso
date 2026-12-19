"""Background jobs and workflow runs interrupted by a restart (owner, 16/11/2026).

    python tests/python/test_jobs_resume_after_restart.py

The owner asked: "Những việc nào đang dang dở kể cả ở cộng sự, ở chat hay team và workflow,
khởi động lại server sau khi update cũng phải khởi động lại tất cả các tiến trình".

- A Kanban job (an assistant's assigned job too) that was mid-run returns to the queue the
  moment the process starts, and the attempt its dead run used is refunded. Previously it sat
  out its 90 s lease and lost one of its three attempts, and on Windows every update kills
  the process outright.
- A workflow run caught mid-run no longer shows "running" forever: it is closed with the
  reason, and a run the owner launched from the workflow's chat leaves one line there.
Real stores on temporary SQLite files, no model is called.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-jobs-resume-')
os.environ['BRAINS_DIR'] = tempfile.mkdtemp(prefix='naota-jobs-resume-brains-')
WORK_DIR = Path(tempfile.mkdtemp(prefix='naota-jobs-resume-w-'))

from task_store import TaskStore  # noqa: E402
import workflow_runs  # noqa: E402

failures = []


def check(label, passed, detail=''):
    line = ('ok   ' if passed else 'FAIL ') + label
    if detail and not passed:
        line += f'  {str(detail)[:500]}'
    print(line)
    if not passed:
        failures.append(label)


def make_brain(name):
    folder = WORK_DIR / name
    folder.mkdir()
    return str(folder)


# Kanban: back in the queue at boot, with the attempt refunded.
tasks = TaskStore(WORK_DIR / 'kanban.sqlite3')
brain = make_brain('brain')
other_brain = make_brain('brain2')


def ready_job(board, title):
    return tasks.enqueue(board, title, 'làm', capability='files', status='ready')


def job(task_id):
    return tasks.get_task(task_id)


report_job = ready_job(brain, 'Viết báo cáo')
queued_job = ready_job(brain, 'Việc chờ')
foreign_job = ready_job(other_brain, 'Việc brain khác')
check(
    'setup: the job is claimed and running with one attempt spent',
    tasks.claim(report_job, 'old-worker')
    and tasks.claim(foreign_job, 'old-worker')
    and job(report_job)['status'] == 'running'
    and job(report_job)['attempts'] == 1,
    job(report_job),
)
lease_ends = job(report_job)['claim_expires_at']
check(
    'the lease is still valid, so the old stale sweep would skip it',
    lease_ends > time.time() and tasks.reclaim_stale(brain, set()) == 0,
)
reclaimed = tasks.reclaim_boot(brain)
after_boot = job(report_job)
check(
    'on boot the interrupted job goes straight back to the queue',
    reclaimed == 1
    and after_boot['status'] == 'ready'
    and after_boot['claimed_by'] == ''
    and after_boot['claim_expires_at'] == 0,
    after_boot,
)
check(
    'the attempt used by the dead run is refunded',
    after_boot['attempts'] == 0,
    after_boot['attempts'],
)
runs = tasks.list_runs(report_job)
check(
    'the dead run is closed as stale, with the reason',
    runs and runs[0]['status'] == 'stale' and runs[0]['error'] == 'server restarted',
    runs,
)
check(
    'a job that was only queued and a job on another brain stay as they were',
    job(queued_job)['status'] == 'ready'
    and job(queued_job)['attempts'] == 0
    and job(foreign_job)['status'] == 'running',
)
check(
    'the job can be claimed again immediately',
    tasks.claim(report_job, 'new-worker') is not None and job(report_job)['attempts'] == 1,
)
tasks.reclaim_boot(brain)
check('a second interruption is refunded as well', job(report_job)['attempts'] == 0)
tasks.claim(report_job, 'w3')
tasks.reclaim_boot(brain)
check(
    'the third interruption keeps the attempt, so a job that crashes the server cannot loop',
    job(report_job)['status'] == 'ready' and job(report_job)['attempts'] == 1,
    job(report_job),
)
check('with nothing running there is nothing to reclaim', tasks.reclaim_boot(brain) == 0)

# Workflow runs.
runs_store = workflow_runs.WorkflowRunStore(WORK_DIR / 'runs.sqlite3')
REPORT_WORKFLOW = {'brain': 'b', 'slug': 'bao-cao', 'name': 'Báo cáo tuần', 'input': 'chạy'}
web_run = runs_store.bat_dau(**REPORT_WORKFLOW, source='web', session_id='s-web')
runs_store.ghi_buoc(web_run, 0, agent='Lan', task='Thu số liệu')
runs_store.ghi_buoc(web_run, 0, output='xong số liệu')
runs_store.ghi_buoc(web_run, 1, agent='Minh', task='Viết báo cáo')
background_run = runs_store.bat_dau(**REPORT_WORKFLOW, source='kanban')
approval_run = runs_store.bat_dau(
    brain='b', slug='duyet', name='Duyệt', input='x', source='web', session_id='s-wait'
)
runs_store.ket_thuc(approval_run, 'waiting', task_id='t1')
finished_run = runs_store.bat_dau(brain='b', slug='xong', name='Xong', input='x', source='web')
runs_store.ket_thuc(finished_run, 'done', output='ok')
boot_time = time.time() + 1
RESTART_REASON = 'Máy chủ khởi động lại giữa chừng'
closed_rows = runs_store.close_cut(boot_time, RESTART_REASON)
check(
    'both runs that were mid-run are closed with the reason',
    sorted(row['id'] for row in closed_rows) == sorted([web_run, background_run])
    and runs_store.lay(web_run)['status'] == 'error'
    and runs_store.lay(web_run)['error'] == RESTART_REASON
    and runs_store.lay(background_run)['status'] == 'error',
    [(row['id'], row['status']) for row in closed_rows],
)
summary = {row['id']: (row['source'], row['session_id'], len(row['steps'])) for row in closed_rows}
check(
    'each closed row tells who started it and how many steps it reached',
    summary == {web_run: ('web', 's-web', 2), background_run: ('kanban', '', 0)},
    closed_rows,
)
check(
    'runs waiting for approval or already done are left alone',
    runs_store.lay(approval_run)['status'] == 'waiting'
    and runs_store.lay(finished_run)['status'] == 'done',
)
time.sleep(0.01)
current_run = runs_store.bat_dau(brain='b', slug='moi', name='Mới', input='x', source='web')
check(
    'a run started by the current process is never closed',
    runs_store.close_cut(boot_time - 2, 'x') == []
    and runs_store.lay(current_run)['status'] == 'running',
)

# The host: the workflow's chat gets a single line, the scheduler's own run gets none.
import main  # noqa: E402

sessions = main.get_store()
chat_session = sessions.create_session(brain='brain', channel='workflow:bao-cao')
host_runs = workflow_runs.get_store()
HOST_WORKFLOW = dict(REPORT_WORKFLOW, brain='brain')
chat_run = host_runs.bat_dau(**HOST_WORKFLOW, source='web', session_id=chat_session)
host_runs.ghi_buoc(chat_run, 0, agent='Lan', task='Thu số liệu')
host_runs.ghi_buoc(chat_run, 0, output='xong')
scheduler_run = host_runs.bat_dau(**HOST_WORKFLOW, source='kanban')
main._PROCESS_STARTED = time.time() + 1
host_closed = main.close_cut_workflow_runs()
chat_lines = sessions.get_messages(chat_session)
check(
    'the host closes both runs',
    sorted(row['id'] for row in host_closed) == sorted([chat_run, scheduler_run])
    and host_runs.lay(chat_run)['status'] == 'error',
)
notice = chat_lines[0]['content'] if chat_lines else ''
check(
    'the workflow chat holds one line: where it stopped, why it was not rerun, what to press',
    len(chat_lines) == 1
    and chat_lines[0]['role'] == 'assistant'
    and 'Báo cáo tuần' in notice
    and '1 bước' in notice
    and 'Chạy' in notice,
    chat_lines,
)
check(
    'a second pass adds no second line',
    main.close_cut_workflow_runs() == [] and len(sessions.get_messages(chat_session)) == 1,
)
tasks_source = (SERVER / 'tasks.py').read_text(encoding='utf-8')
check(
    'the Kanban feature reclaims once per process and before it starts dispatching',
    'self.store.reclaim_boot(board)' in tasks_source
    and tasks_source.index('self._reclaim_after_restart()\n')
    < tasks_source.index('asyncio.create_task(self._dispatch_forever()'),
)
check('this file has no em dash', chr(0x2014) not in open(__file__, encoding='utf-8').read())

if failures:
    print(f'\nFAILED {len(failures)}: ' + '; '.join(failures))
    raise SystemExit(1)
print('\nALL OK')
