"""What a "Needs you" Kanban job asks of the owner, on the assistant's Jobs tab.

    python tests/run.py agent_jobs_ask

The old card only said "Waiting for you: <first 200 characters of the result>" and offered Open
and Cancel. `agent_jobs.ask_of` now names the case (question, failed check, review, permission,
stuck) and hands over what the owner needs to decide: the full question (so a question at the
end of a long result is no longer cut off), the checker's points and the work already done. The
Fix button may send a note along with the redo (`note` on POST /kanban/task/acceptance).
Runs on the real task store and the real Kanban router; no model is involved.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import inspect
import tempfile
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_jobs
import task_store
import tasks
from tasks import TasksDeps, TasksFeature

failing = []


def check(label, passed, detail=''):
    if passed:
        print('ok   ' + label)
        return
    print('FAIL ' + label + (f'  {str(detail)[:600]}' if detail else ''))
    failing.append(label)


def blocked(task_id, kind, reason, **fields):
    """A blocked task row as the store hands it to ask_of."""
    return {
        'id': task_id,
        'status': 'blocked',
        'block_kind': kind,
        'block_reason': reason,
        **fields,
    }


def shared_rules():
    """agent_jobs must agree with the Tasks page on markers and on how checker points split."""
    check(
        'same failed-check marker as the store',
        agent_jobs.ACCEPTANCE_FAILED == task_store.ACCEPTANCE_FAILED,
    )
    check('same question marker as the worker', agent_jobs.NEEDS_INPUT == tasks.NEEDS_INPUT)
    reasons = (
        '',
        'Thiếu nguồn.',
        '- Thiếu nguồn\n- Sai ngày\n- Sai giá\n- Thừa',
        'Câu một. Câu hai! Câu ba? Câu bốn.',
        '1) Một\n2) Hai',
        'x' * 300,
        'Một dòng; hai ý',
    )
    pairs = [
        (text, agent_jobs.acceptance_points(text), tasks.acceptance_points(text))
        for text in reasons
    ]
    mismatches = [pair for pair in pairs if pair[1] != pair[2]]
    check(
        'checker points split exactly like the bell message (tasks.acceptance_points)',
        not mismatches,
        mismatches,
    )


def question_cases():
    question = 'Lệnh #T11 chạm stop trước hay chạm TP trước?'
    long_result = (
        'Đã chấm 10 lệnh trong nhật ký. ' * 20
        + f'\n\n[[NEEDS_INPUT]] {question}\n'
        + 'Dữ liệu nến 1 phút không đủ để biết thứ tự.'
    )
    ask = agent_jobs.ask_of(
        blocked(
            't1',
            'needs_input',
            'Lệnh #T11 chạm stop trước',
            result=long_result,
            metadata={'qa': [{'q': question}]},
        )
    )
    check(
        'question: kind, answer route, task id',
        ask['kind'] == 'question' and ask['via'] == 'answer' and ask['task_id'] == 't1',
        ask,
    )
    text = ask['text']
    check(
        'question: the whole question from the marker on, even at the end of a long result',
        text.startswith(question)
        and 'không đủ để biết thứ tự' in text
        and '[[NEEDS_INPUT]]' not in text,
        text,
    )
    check(
        'question: the work before the question rides along, short',
        ask['did'].startswith('Đã chấm 10 lệnh') and len(ask['did']) <= agent_jobs.DID_CHARS,
        ask['did'],
    )

    stored_only = 'Gửi báo giá cho chị Lan hay anh Minh?'
    ask = agent_jobs.ask_of(
        blocked(
            't1', 'needs_input', 'Gửi cho ai?', result='', metadata={'qa': [{'q': stored_only}]}
        )
    )
    check(
        'question without the marker in the result: the stored question',
        ask['text'] == stored_only,
        ask,
    )

    answered_log = {'qa': [{'q': 'Đã hỏi', 'a': 'Đã trả lời'}]}
    ask = agent_jobs.ask_of(blocked('t1', 'needs_input', 'Cũ?', result='', metadata=answered_log))
    check(
        'question already answered in the log: falls back to the block reason',
        ask['text'] == 'Cũ?',
        ask,
    )


def other_cases():
    ask = agent_jobs.ask_of(
        blocked(
            't2',
            'acceptance_failed',
            '- Đoán thứ tự chạm stop dù thiếu dữ liệu\n- Thiếu nguồn số liệu',
            result='Bảng chấm lệnh xong.',
            metadata={'acceptance_fixes': 1},
        )
    )
    check(
        "failed check: the checker's points, the work done, and that it already fixed itself once",
        ask['kind'] == 'check'
        and ask['points'] == ['Đoán thứ tự chạm stop dù thiếu dữ liệu', 'Thiếu nguồn số liệu']
        and ask['did'] == 'Bảng chấm lệnh xong.'
        and ask['retried'] is True,
        ask,
    )
    review_row = {'id': 't3', 'status': 'review', 'result': 'Bài viết đã xong', 'metadata': {}}
    ask = agent_jobs.ask_of(review_row)
    check(
        'review: kind and result',
        ask == {'task_id': 't3', 'kind': 'review', 'did': 'Bài viết đã xong'},
        ask,
    )
    ask = agent_jobs.ask_of(blocked('t4', 'capability', tasks.LY_DO_CAN_QUYEN))
    check(
        'permission: kind only, the card says it in plain words',
        ask == {'task_id': 't4', 'kind': 'permission'},
        ask,
    )
    finished = {
        'id': 't5',
        'status': 'done',
        'result': 'Đã soạn 3 email.\n[[NEEDS_INPUT]] Gửi luôn hay chờ duyệt?',
    }
    ask = agent_jobs.ask_of(finished)
    check(
        'finished job ending in a question: answered through a follow-up note',
        ask['kind'] == 'question'
        and ask['via'] == 'followup'
        and ask['text'] == 'Gửi luôn hay chờ duyệt?'
        and ask['did'] == 'Đã soạn 3 email.',
        ask,
    )
    ask = agent_jobs.ask_of(blocked('t6', 'transient', 'TimeoutError: read 30s'))
    check(
        'technical hitch: stuck, the raw error stays out',
        ask == {'task_id': 't6', 'kind': 'stuck', 'text': ''},
        ask,
    )
    limit_note = 'Gói Claude hết lượt, chạy lại lúc 15:00'
    ask = agent_jobs.ask_of(blocked('t7', 'limit', limit_note))
    check(
        'plan limit: stuck with the reason already written for people',
        ask['text'] == limit_note,
        ask,
    )


async def always_reported(*_args, **_kwargs):
    return True


async def no_workflow_steps(*_args, **_kwargs):
    # An async generator that ends at once: the feature never runs a workflow here.
    return
    yield


def write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


class BoardView:
    """The two board calls _kanban_jobs makes, answered by the real store."""

    def __init__(self, task_db):
        self.task_db = task_db

    def list_tasks(self, root, include_archived=False, limit=500):
        return self.task_db.list_tasks(root, include_archived=include_archived, limit=limit)

    def board_mode(self, root):
        return self.task_db.board_mode(root)


def build_feature(work_dir):
    brain_dir = work_dir / 'brain'
    brain_dir.mkdir()
    deps = TasksDeps(
        brain_root=lambda value: str(brain_dir),
        atomic_write_text=write_file,
        execute_workflow=no_workflow_steps,
        workflows_dir=lambda brain: Path(brain) / 'workflows',
        build_system_prompt=lambda brain: 'system',
        aux_model=lambda: None,
        safe_tools=['Read'],
        state_dir=work_dir / 'state',
        scheduler_brains=lambda: [str(brain_dir)],
        report=always_reported,
    )
    return TasksFeature(deps), brain_dir


def meo_job(task_db, root, title, nonce):
    return task_db.enqueue(
        root,
        title,
        'x',
        capability='files',
        status='ready',
        idempotency_key=agent_jobs.assign_key('ak_1', 'meo', nonce),
    )


def find_job(task_db, root, task_id):
    jobs = agent_jobs._kanban_jobs('ak_1', 'meo', root, None, BoardView(task_db), None, None)
    return jobs, next((job for job in jobs if job['id'] == f'kanban:{task_id}'), None)


def jobs_tab_and_routes():
    feature, brain_dir = build_feature(Path(tempfile.mkdtemp(prefix='naota-agent-jobs-ask-')))
    root = feature._ensure(str(brain_dir))
    task_db = feature.store

    checked_id = meo_job(task_db, root, 'Review lệnh · Miêu Miêu', 'n1')
    assert task_db.claim(checked_id, 'w')
    task_db.complete(checked_id, 'w', 'Bảng chấm lệnh', metadata={})
    task_db.set_acceptance(checked_id, 'failed', '- Đoán thứ tự chạm stop\n- Thiếu nguồn')
    jobs, job = find_job(task_db, root, checked_id)
    check(
        'Jobs tab: the failed check lands in Needs you with its ask',
        job
        and job['bucket'] == 'needs_you'
        and job['ask']['kind'] == 'check'
        and job['ask']['points'] == ['Đoán thứ tự chạm stop', 'Thiếu nguồn']
        and job['ask']['task_id'] == checked_id,
        job,
    )
    check(
        'Jobs tab: jobs not waiting on the owner carry no ask',
        all(entry.get('ask') is None for entry in jobs if entry['bucket'] != 'needs_you'),
    )

    # A job queued behind another job of the same assistant names that job on its Waiting card,
    # and when AI self-running is off the card offers to start this one by hand.
    running_id = meo_job(task_db, root, 'Tổng hợp lệnh tuần · Miêu Miêu', 'n2')
    assert task_db.claim(running_id, 'w2')
    task_db.set_orchestration(root, 'auto')  # a brand-new brain begins with it off
    queued_id = meo_job(task_db, root, 'Ghi nhật ký lệnh mới · Miêu Miêu', 'n3')
    _, queued = find_job(task_db, root, queued_id)
    check(
        "Waiting: behind the assistant's running job, named",
        queued
        and queued['bucket'] == 'waiting'
        and queued['next'] == {'code': 'agent_busy', 'title': 'Tổng hợp lệnh tuần · Miêu Miêu'},
        queued and queued['next'],
    )
    check(
        'Waiting with AI self-running on: no start offer',
        queued and queued['start'] is None,
        queued,
    )
    task_db.set_orchestration(root, 'off')
    jobs, queued = find_job(task_db, root, queued_id)
    check(
        'Waiting with AI self-running off: says so and offers to start this one',
        queued
        and queued['next'] == {'code': 'board_off'}
        and queued['board_off']
        and queued['start'] == {'task_id': queued_id},
        queued,
    )
    check(
        'only queued jobs get the start offer',
        all(entry['start'] is None for entry in jobs if entry['bucket'] != 'waiting'),
    )
    task_db.set_orchestration(root, 'auto')

    app = FastAPI()
    app.include_router(feature.router)
    client = TestClient(app)
    brain = str(brain_dir)

    def decide(decision, **extra):
        form = {'id': checked_id, 'decision': decision, 'brain': brain, **extra}
        return client.post('/kanban/task/acceptance', data=form).json()

    fixed = decide('fix', note='Ghi rõ nguồn nến')
    task = task_db.get_task(checked_id)
    log = (task.get('metadata') or {}).get('qa') or []
    check(
        'Fix with a note: the job goes back to the queue',
        fixed.get('ok') and task['status'] == 'ready',
        fixed,
    )
    check(
        "Fix with a note: the redo reads the checker's reason, then the owner's note",
        len(log) >= 2
        and log[-2].get('kind') == 'acceptance_fix'
        and 'Ghi rõ nguồn nến' in str(log[-1]),
        log,
    )
    kept = decide('accept')
    check(
        'Keep as is on a job no longer waiting: refused in plain words',
        kept.get('ok') is False and kept.get('error'),
        kept,
    )

    # Retry and Allow both report whether the board will pick the job up, so a card never
    # claims the job carries on while it is only waiting.
    task_db.set_orchestration(root, 'off')
    retried = client.post('/kanban/task/retry', data={'id': checked_id, 'brain': brain}).json()
    check(
        'Retry reports AI self-running off',
        retried.get('ok') and retried.get('orchestration') == 'off',
        retried,
    )
    feature_source = inspect.getsource(type(feature))
    grant_start = feature_source.index("'/kanban/task/grant'")
    grant_route = feature_source[grant_start : feature_source.index("'/kanban/task/retry'")]
    check('Allow reports the board mode too', "'orchestration'" in grant_route, grant_route[-300:])
    task_db.close()


shared_rules()
question_cases()
other_cases()
jobs_tab_and_routes()

print('\n' + (f'ĐỎ {len(failing)} mục' if failing else 'XANH'))
raise SystemExit(1 if failing else 0)
