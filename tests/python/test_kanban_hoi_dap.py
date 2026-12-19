"""Kanban jobs may pause on a question; once the owner replies, the job resumes with that reply.

The old behaviour: `[[NEEDS_INPUT]]` could block a job, but the owner had nowhere to type a reply.
Retry simply restarted the job without passing anything on, so the worker asked the very same
question again. Following the `ask_user` idea from OpenMuse, the question is now a job state of its
own, and the reply is handed to the following run.
"""

from _paths import ROOT  # noqa: E402
import asyncio
import contextlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import tasks
from task_store import TaskStore
from tasks import TasksDeps
from tasks import TasksFeature

TASK_PLUGIN_FILE = ROOT / 'system' / 'plugins' / 'naota-task' / 'plugin.py'
NEEDS_INPUT = '[[NEEDS_INPUT]]'
WHICH_CUSTOMER = 'Gửi cho khách nào?'


def write_text_file(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


async def no_workflow_events(*_args, **_kwargs):
    for event in ():
        yield event


class ReportLog(list):
    """Keeps every report the feature sends out; pass the bound `send` as the report callback."""

    async def send(self, chat_id, text, **kwargs):
        self.append({'chat_id': chat_id, 'text': text, **kwargs})
        return True

    def question_keys(self):
        return [entry['dedup'] for entry in self if entry.get('viec', {}).get('status') == 'hoi']


def build_feature(tmp_path, reports):
    brain = tmp_path / 'Brain'
    brain.mkdir(exist_ok=True)
    brain_dir = str(brain)
    feature = TasksFeature(
        TasksDeps(
            brain_root=lambda _name: brain_dir,
            atomic_write_text=write_text_file,
            execute_workflow=no_workflow_events,
            workflows_dir=lambda _name: brain / 'workflows',
            build_system_prompt=lambda _name: 'system',
            aux_model=lambda: None,
            safe_tools=['Read', 'Write'],
            state_dir=tmp_path / 'state',
            scheduler_brains=lambda: [brain_dir],
            report=reports.send,
        )
    )
    return feature, brain


@contextlib.contextmanager
def quote_desk(tmp_path):
    """A feature with its report log, closed again when the test is done with it."""
    reports = ReportLog()
    feature, brain = build_feature(tmp_path, reports)
    try:
        yield feature, brain, reports
    finally:
        feature.store.close()


def run_once(feature, task_id, worker_output):
    """Claim the job, then let one worker pass finish with `worker_output` as its result."""

    async def stub_execute(task):
        asked = NEEDS_INPUT in worker_output
        return worker_output, '', asked, {'provider': 'test'}

    feature._execute = stub_execute
    claimed = feature.store.claim(task_id, 'w-test')
    assert claimed, 'the job must be claimable'
    asyncio.run(feature._run_worker(claimed, 'w-test'))
    return feature.store.get_task(task_id)


def queue_quote_job(feature, brain, chat_id='web:sess-1'):
    return feature.store.enqueue(
        feature._ensure(str(brain)),
        'Gửi báo giá',
        'gửi báo giá cho khách mới',
        capability='files',
        status='ready',
        chat_id=chat_id,
    )


def answer(feature, task_id, text, brain=None):
    if brain is None:
        return asyncio.run(feature.answer(task_id, text))
    return asyncio.run(feature.answer(task_id, text, brain=str(brain)))


def ask_which_customer(feature, task_id, done_so_far=''):
    return run_once(feature, task_id, f'{done_so_far}{NEEDS_INPUT} {WHICH_CUSTOMER}')


# When the worker asks ---------------------------------------------------------


def test_question_is_stored_and_reported_once(tmp_path):
    with quote_desk(tmp_path) as (feature, brain, reports):
        task_id = queue_quote_job(feature, brain)
        question = 'Gửi cho khách nào, anh Minh hay chị Lan?'

        task = run_once(feature, task_id, f'Đã soạn xong báo giá.\n{NEEDS_INPUT} {question}')

        assert task['status'] == 'blocked' and task['block_kind'] == 'needs_input'
        qa_log = task['metadata']['qa']
        assert len(qa_log) == 1 and qa_log[0]['q'] == question
        # What the worker already finished travels with the question; there is no reply yet.
        assert 'Đã soạn xong báo giá' in qa_log[0]['progress'] and 'a' not in qa_log[0]
        assert task['attempts'] == 1

        # A single notice, addressed to the chat the job was queued from.
        assert len(reports) == 1, reports
        notice = reports[0]
        assert notice['chat_id'] == 'web:sess-1'
        assert 'Gửi cho khách nào' in notice['text'] and task_id in notice['text']
        assert notice['viec']['status'] == 'hoi' and notice['viec']['id'] == task_id
        assert notice['dedup'].startswith(f'ask:{task_id}:')
        assert notice['quiet'] is False


# When the owner replies -------------------------------------------------------


def test_reply_requeues_without_charging_an_attempt_and_reaches_the_prompt(tmp_path):
    with quote_desk(tmp_path) as (feature, brain, _reports):
        task_id = queue_quote_job(feature, brain)
        ask_which_customer(feature, task_id, done_so_far='Đã soạn xong báo giá.\n')
        attempts_when_asked = feature.store.get_task(task_id)['attempts']

        outcome = answer(feature, task_id, 'Gửi chị Lan, qua Zalo', brain)
        assert outcome['ok'] and outcome['status'] == 'ready', outcome
        task = feature.store.get_task(task_id)
        assert task['status'] == 'ready' and task['block_kind'] == '' and task['block_reason'] == ''
        assert task['metadata']['qa'][-1]['a'] == 'Gửi chị Lan, qua Zalo'
        events = feature.store.list_events(task_id)
        assert any(event['event_type'] == 'answered' for event in events)

        # With the question closed, a second reply is turned away.
        assert not answer(feature, task_id, 'Gửi anh Minh', brain)['ok']

        # The next run costs no extra attempt, and its prompt holds the question, the reply and
        # the work the earlier run had already done.
        claimed = feature.store.claim(task_id, 'w-2')
        assert claimed['attempts'] == attempts_when_asked
        seen_prompts = []

        async def record_prompt(cli, prompt):
            seen_prompts.append(prompt)
            return 'Đã gửi báo giá cho chị Lan.', '', []

        # Remove run_once's stub so the feature's own _execute assembles the prompt.
        del feature._execute
        feature._base_cli = lambda *a, **k: type('Cli', (), {})()
        feature._query = record_prompt
        asyncio.run(feature._execute(claimed))
        prompt = seen_prompts[-1]
        assert 'HỎI ĐÁP VỚI CHỦ' in prompt
        assert WHICH_CUSTOMER in prompt and 'Gửi chị Lan, qua Zalo' in prompt
        assert 'Đã soạn xong báo giá' in prompt and 'KHÔNG làm lại' in prompt


def test_several_rounds_keep_their_order(tmp_path):
    with quote_desk(tmp_path) as (feature, brain, reports):
        task_id = queue_quote_job(feature, brain)
        rounds = [(WHICH_CUSTOMER, 'Chị Lan'), ('Giá có gồm VAT không?', 'Đã gồm VAT')]
        for question, reply in rounds:
            run_once(feature, task_id, f'{NEEDS_INPUT} {question}')
            answer(feature, task_id, reply, brain)

        task = feature.store.get_task(task_id)
        assert [entry['q'] for entry in task['metadata']['qa']] == [q for q, _ in rounds]
        qa_block = TasksFeature._hoi_dap(task)
        assert qa_block.index('Chị Lan') < qa_block.index('Đã gồm VAT')
        notice_keys = reports.question_keys()
        assert len(notice_keys) == 2 and len(set(notice_keys)) == 2
        assert task['attempts'] == 0

        # Repeating an earlier question still produces a notice key of its own.
        ask_which_customer(feature, task_id)
        notice_keys = reports.question_keys()
        assert len(set(notice_keys)) == len(notice_keys) == 3


def test_reply_is_refused_when_it_does_not_fit(tmp_path):
    with quote_desk(tmp_path) as (feature, brain, _reports):
        task_id = queue_quote_job(feature, brain)
        # No question has been asked so far.
        assert not answer(feature, task_id, 'gì đó', brain)['ok']
        ask_which_customer(feature, task_id)
        assert not answer(feature, task_id, '   ', brain)['ok']
        assert not answer(feature, 't_khong_co', 'Chị Lan')['ok']
        # The reply card in the chat box passes no brain; the reply must go through anyway.
        assert answer(feature, task_id, 'Chị Lan')['ok']


def test_job_blocked_by_an_older_build_can_still_be_answered(tmp_path):
    """An older build blocked needs_input jobs without a Q&A log, keeping the question in
    block_reason only."""
    legacy_brain = tmp_path / 'brain'
    legacy_brain.mkdir()
    store = TaskStore(tmp_path / 'q.sqlite3')
    try:
        task_id = store.enqueue(
            str(legacy_brain), 'Cũ', 'việc cũ', capability='files', status='ready'
        )
        store.claim(task_id, 'w')
        store.block(task_id, 'w', 'needs_input', 'Thiếu số tài khoản nhận tiền')

        task, error = store.answer(task_id, 'VCB 0123')
        assert not error and task['status'] == 'ready'
        qa_log = task['metadata']['qa']
        assert qa_log == [dict(qa_log[0])]
        assert qa_log[0]['q'] == 'Thiếu số tài khoản nhận tiền'
        assert qa_log[0]['a'] == 'VCB 0123'
    finally:
        store.close()


def test_a_failed_acceptance_check_is_not_a_question_for_the_owner(tmp_path):
    # A rejected acceptance check used to show up as a "needs your answer" card carrying only
    # the checker's reason. Now the first rejection goes back to the worker and the second one
    # waits for the owner's buttons; no reply box is ever offered.
    with quote_desk(tmp_path) as (feature, brain, _reports):
        task_id = queue_quote_job(feature, brain)

        async def reject_every_time(task, result):
            return False, 'thiếu ảnh sản phẩm', 'ai'

        feature._check_acceptance = reject_every_time
        task = run_once(feature, task_id, 'Đã viết bài.')
        assert task['status'] == 'ready' and task['metadata']['qa'][-1]['kind'] == 'acceptance_fix'
        task = run_once(feature, task_id, 'Đã viết bài.')
        assert task['status'] == 'blocked' and task['block_kind'] == 'acceptance_failed'
        assert 'thiếu ảnh sản phẩm' in task['block_reason']
        assert not answer(feature, task_id, 'Dùng ảnh trong attachments/sp1.jpg', brain)['ok']


# Replying through the naota_task chat tool -----------------------------------


def load_task_plugin():
    spec = importlib.util.spec_from_file_location('naota_task_plugin_hoi_dap', TASK_PLUGIN_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_naota_task_tool_answer_op(tmp_path, monkeypatch):
    with quote_desk(tmp_path) as (feature, brain, _reports):
        monkeypatch.setattr(tasks, 'current', lambda: feature)
        plugin = load_task_plugin()
        tool_context = SimpleNamespace(vault_root=str(brain))

        def call_tool(args):
            return asyncio.run(plugin._chay(args, tool_context))

        def queue_job(title, intent):
            return feature.store.enqueue(
                feature._ensure(str(brain)), title, intent, capability='files', status='ready'
            )

        assert 'Không có việc nào' in call_tool({'op': 'answer', 'answer': 'x'})

        waiting = queue_quote_job(feature, brain)
        ask_which_customer(feature, waiting)
        assert 'CHỜ TRẢ LỜI: Gửi cho khách nào?' in call_tool({'op': 'list'})

        # Only one job is waiting, so the reply needs no id.
        reply = call_tool({'op': 'answer', 'answer': 'Chị Lan'})
        assert reply.startswith('Đã chuyển câu trả lời cho việc ' + waiting), reply
        assert feature.store.get_task(waiting)['metadata']['qa'][-1]['a'] == 'Chị Lan'
        assert 'AI tự vận hành' in reply

        # Two jobs waiting: the tool wants an id and names both candidates.
        post_job = queue_job('Đăng bài', 'đăng bài fanpage')
        ads_job = queue_job('Chạy ads', 'chạy ads')
        run_once(feature, post_job, f'{NEEDS_INPUT} Đăng lúc mấy giờ?')
        run_once(feature, ads_job, f'{NEEDS_INPUT} Ngân sách bao nhiêu?')
        reply = call_tool({'op': 'answer', 'answer': '8 giờ tối'})
        assert reply.startswith('ERROR') and post_job in reply and ads_job in reply
        reply = call_tool({'op': 'answer', 'id': post_job, 'answer': '8 giờ tối'})
        assert reply.startswith('Đã chuyển'), reply
        assert 'ERROR' in call_tool({'op': 'answer', 'id': 't_khac', 'answer': 'x'})


if __name__ == '__main__':
    import sys

    if importlib.util.find_spec('pytest') is None:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    import pytest

    sys.exit(pytest.main([__file__, '-q']))
