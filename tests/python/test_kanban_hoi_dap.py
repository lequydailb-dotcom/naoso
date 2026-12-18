"""A Kanban job can stop to ask a question; the owner answers and the job carries on with it.

Before this, `[[NEEDS_INPUT]]` could block a job but there was nowhere to reply.
Pressing Retry started the job over and nobody told the worker the answer, so
it asked exactly the same thing again. Borrowing the `ask_user` idea from
OpenMuse: the question becomes a state of the job, and the answer is fed into
the next run.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
from pathlib import Path

from task_store import TaskStore
from tasks import TasksDeps
from tasks import TasksFeature

TASK_PLUGIN_FILE = ROOT / 'system' / 'plugins' / 'naota-task' / 'plugin.py'
NEEDS_INPUT = '[[NEEDS_INPUT]]'
WHICH_CUSTOMER = 'Gửi cho khách nào?'


def _write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def _empty_workflow_stream(*_args, **_kwargs):
    if False:
        yield {}


class ReportLog(list):
    """Collects every report the feature sends; the instance's `send` is the callback."""

    async def send(self, chat_id, text, **kwargs):
        self.append({'chat_id': chat_id, 'text': text, **kwargs})
        return True

    def question_keys(self):
        return [entry['dedup'] for entry in self if entry.get('viec', {}).get('status') == 'hoi']


def build_feature(tmp_path, reports):
    brain = tmp_path / 'Brain'
    brain.mkdir(exist_ok=True)
    deps = TasksDeps(
        brain_root=lambda value: str(brain),
        atomic_write_text=_write_file,
        execute_workflow=_empty_workflow_stream,
        workflows_dir=lambda name: brain / 'workflows',
        build_system_prompt=lambda name: 'system',
        aux_model=lambda: None,
        safe_tools=['Read', 'Write'],
        state_dir=tmp_path / 'state',
        scheduler_brains=lambda: [str(brain)],
        report=reports.send,
    )
    return TasksFeature(deps), brain


def run_once(feature, task_id, worker_output):
    """Claim the job and run one worker pass that returns `worker_output`."""

    async def execute(task):
        asked = NEEDS_INPUT in worker_output
        return worker_output, '', asked, {'provider': 'test'}

    feature._execute = execute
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


# Asking ---------------------------------------------------------------------


def test_hoi_luu_cau_hoi_va_bao_rieng_mot_lan(tmp_path):
    reports = ReportLog()
    feature, brain = build_feature(tmp_path, reports)
    task_id = queue_quote_job(feature, brain)
    question = 'Gửi cho khách nào, anh Minh hay chị Lan?'

    task = run_once(feature, task_id, f'Đã soạn xong báo giá.\n{NEEDS_INPUT} {question}')

    assert task['status'] == 'blocked' and task['block_kind'] == 'needs_input'
    qa_log = task['metadata']['qa']
    assert len(qa_log) == 1 and qa_log[0]['q'] == question
    # The work done so far is kept with the question; no answer yet.
    assert 'Đã soạn xong báo giá' in qa_log[0]['progress'] and 'a' not in qa_log[0]
    assert task['attempts'] == 1

    # Exactly one notice, sent back to the chat that queued the job.
    assert len(reports) == 1, reports
    notice = reports[0]
    assert notice['chat_id'] == 'web:sess-1'
    assert 'Gửi cho khách nào' in notice['text'] and task_id in notice['text']
    assert notice['viec']['status'] == 'hoi' and notice['viec']['id'] == task_id
    assert notice['dedup'].startswith(f'ask:{task_id}:')
    assert notice['quiet'] is False
    feature.store.close()


# Answering ------------------------------------------------------------------


def test_tra_loi_dua_viec_ve_hang_doi_khong_ton_luot_va_nap_vao_prompt(tmp_path):
    reports = ReportLog()
    feature, brain = build_feature(tmp_path, reports)
    task_id = queue_quote_job(feature, brain)
    run_once(feature, task_id, f'Đã soạn xong báo giá.\n{NEEDS_INPUT} {WHICH_CUSTOMER}')
    attempts_when_asked = feature.store.get_task(task_id)['attempts']

    outcome = answer(feature, task_id, 'Gửi chị Lan, qua Zalo', brain)
    assert outcome['ok'] and outcome['status'] == 'ready', outcome
    task = feature.store.get_task(task_id)
    assert task['status'] == 'ready' and task['block_kind'] == '' and task['block_reason'] == ''
    assert task['metadata']['qa'][-1]['a'] == 'Gửi chị Lan, qua Zalo'
    assert any(event['event_type'] == 'answered' for event in feature.store.list_events(task_id))

    # The question is closed now; a second answer is refused.
    assert not answer(feature, task_id, 'Gửi anh Minh', brain)['ok']

    # Next run: no extra attempt is charged, and the prompt carries the
    # question, the answer and what the previous run already did.
    claimed = feature.store.claim(task_id, 'w-2')
    assert claimed['attempts'] == attempts_when_asked
    captured = {}

    async def capture_prompt(cli, prompt):
        captured['prompt'] = prompt
        return 'Đã gửi báo giá cho chị Lan.', '', []

    del feature._execute  # drop run_once's stub so the real _execute builds the prompt
    feature._base_cli = lambda *a, **k: type('Cli', (), {})()
    feature._query = capture_prompt
    asyncio.run(feature._execute(claimed))
    prompt = captured['prompt']
    assert 'HỎI ĐÁP VỚI CHỦ' in prompt
    assert WHICH_CUSTOMER in prompt and 'Gửi chị Lan, qua Zalo' in prompt
    assert 'Đã soạn xong báo giá' in prompt and 'KHÔNG làm lại' in prompt
    feature.store.close()


def test_hoi_nhieu_lan_giu_lich_su_theo_thu_tu(tmp_path):
    reports = ReportLog()
    feature, brain = build_feature(tmp_path, reports)
    task_id = queue_quote_job(feature, brain)
    rounds = [(WHICH_CUSTOMER, 'Chị Lan'), ('Giá có gồm VAT không?', 'Đã gồm VAT')]
    for question, reply in rounds:
        run_once(feature, task_id, f'{NEEDS_INPUT} {question}')
        answer(feature, task_id, reply, brain)

    task = feature.store.get_task(task_id)
    assert [entry['q'] for entry in task['metadata']['qa']] == [q for q, _ in rounds]
    history_block = TasksFeature._hoi_dap(task)
    assert history_block.index('Chị Lan') < history_block.index('Đã gồm VAT')
    keys = reports.question_keys()
    assert len(keys) == 2 and keys[0] != keys[1]
    assert task['attempts'] == 0

    # Asking the same question again still gets a fresh notice key.
    run_once(feature, task_id, f'{NEEDS_INPUT} {WHICH_CUSTOMER}')
    keys = reports.question_keys()
    assert len(keys) == 3 and len(set(keys)) == 3
    feature.store.close()


def test_tra_loi_bi_tu_choi_dung_luc(tmp_path):
    feature, brain = build_feature(tmp_path, ReportLog())
    task_id = queue_quote_job(feature, brain)
    # Nothing has been asked yet.
    assert not answer(feature, task_id, 'gì đó', brain)['ok']
    run_once(feature, task_id, f'{NEEDS_INPUT} {WHICH_CUSTOMER}')
    assert not answer(feature, task_id, '   ', brain)['ok']
    assert not answer(feature, 't_khong_co', 'Chị Lan')['ok']
    # The card inside the chat box sends no brain, and that must still work.
    assert answer(feature, task_id, 'Chị Lan')['ok']
    feature.store.close()


def test_viec_ket_tu_ban_cu_van_tra_loi_duoc(tmp_path):
    """A job blocked on needs_input by an older build has no Q&A log; its question lives in
    block_reason."""
    store = TaskStore(tmp_path / 'q.sqlite3')
    root = str(tmp_path / 'brain')
    Path(root).mkdir()
    task_id = store.enqueue(root, 'Cũ', 'việc cũ', capability='files', status='ready')
    store.claim(task_id, 'w')
    store.block(task_id, 'w', 'needs_input', 'Thiếu số tài khoản nhận tiền')

    task, error = store.answer(task_id, 'VCB 0123')
    assert not error and task['status'] == 'ready'
    qa_log = task['metadata']['qa']
    assert qa_log == [dict(qa_log[0])]
    assert qa_log[0]['q'] == 'Thiếu số tài khoản nhận tiền'
    assert qa_log[0]['a'] == 'VCB 0123'
    store.close()


def test_a_failed_acceptance_check_is_not_a_question_for_the_owner(tmp_path):
    # This once turned into a "needs your answer" card that only held the
    # checker's reason. Now the first miss returns to the worker and the second
    # waits on the owner's buttons; a reply box never appears.
    feature, brain = build_feature(tmp_path, ReportLog())
    task_id = queue_quote_job(feature, brain)

    async def always_reject(task, result):
        return False, 'thiếu ảnh sản phẩm', 'ai'

    feature._check_acceptance = always_reject
    task = run_once(feature, task_id, 'Đã viết bài.')
    assert task['status'] == 'ready' and task['metadata']['qa'][-1]['kind'] == 'acceptance_fix'
    task = run_once(feature, task_id, 'Đã viết bài.')
    assert task['status'] == 'blocked' and task['block_kind'] == 'acceptance_failed'
    assert 'thiếu ảnh sản phẩm' in task['block_reason']
    assert not answer(feature, task_id, 'Dùng ảnh trong attachments/sp1.jpg', brain)['ok']
    feature.store.close()


# The naota_task chat tool ---------------------------------------------------


def load_task_plugin():
    spec = importlib.util.spec_from_file_location('naota_task_plugin_hoi_dap', TASK_PLUGIN_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_tool_naota_task_op_answer(tmp_path, monkeypatch):
    import tasks as tasks_mod

    feature, brain = build_feature(tmp_path, ReportLog())
    monkeypatch.setattr(tasks_mod, 'current', lambda: feature)
    plugin = load_task_plugin()

    class ToolContext:
        vault_root = str(brain)

    def call_tool(args):
        return asyncio.run(plugin._chay(args, ToolContext()))

    def queue_job(title, intent):
        root = feature._ensure(str(brain))
        return feature.store.enqueue(root, title, intent, capability='files', status='ready')

    assert 'Không có việc nào' in call_tool({'op': 'answer', 'answer': 'x'})

    asking = queue_quote_job(feature, brain)
    run_once(feature, asking, f'{NEEDS_INPUT} {WHICH_CUSTOMER}')
    assert 'CHỜ TRẢ LỜI: Gửi cho khách nào?' in call_tool({'op': 'list'})

    # With a single waiting job no id is needed.
    reply = call_tool({'op': 'answer', 'answer': 'Chị Lan'})
    assert reply.startswith('Đã chuyển câu trả lời cho việc ' + asking), reply
    assert feature.store.get_task(asking)['metadata']['qa'][-1]['a'] == 'Chị Lan'
    assert 'AI tự vận hành' in reply

    # With two waiting jobs the tool asks for an id and lists both.
    post_job = queue_job('Đăng bài', 'đăng bài fanpage')
    ads_job = queue_job('Chạy ads', 'chạy ads')
    run_once(feature, post_job, f'{NEEDS_INPUT} Đăng lúc mấy giờ?')
    run_once(feature, ads_job, f'{NEEDS_INPUT} Ngân sách bao nhiêu?')
    reply = call_tool({'op': 'answer', 'answer': '8 giờ tối'})
    assert reply.startswith('ERROR') and post_job in reply and ads_job in reply
    reply = call_tool({'op': 'answer', 'id': post_job, 'answer': '8 giờ tối'})
    assert reply.startswith('Đã chuyển'), reply
    assert 'ERROR' in call_tool({'op': 'answer', 'id': 't_khac', 'answer': 'x'})
    feature.store.close()


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
