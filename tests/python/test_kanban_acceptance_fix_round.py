"""When the acceptance check fails, the worker gets one retry before the owner decides.

    python -m pytest tests/python/test_kanban_acceptance_fix_round.py

The owner reported a background job that missed its acceptance criteria and
then sat under "Background job needs your answer" with an empty reply box. The
card only repeated the checker's complaint ("section X is numbered wrong"), so
there was nothing to answer: the worker had simply fallen short. The fix pinned
here: on the first miss the job goes back to its worker together with the
checker's reason; on a second miss it parks as `acceptance_failed` and the
owner sees two buttons, "Fix and run again" and "Accept as is".
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import json
import re

import task_store as ts_mod
from task_store import ACCEPTANCE_FAILED
from task_store import TaskStore
from tasks import TasksDeps
from tasks import TasksFeature

TASK_PLUGIN_FILE = ROOT / 'system' / 'plugins' / 'naota-task' / 'plugin.py'
CRITERION = 'Sections are numbered 1 to 5'
FIRST_MISS = 'Section 3 is numbered 4'
SECOND_MISS = 'Section 5 is missing'
OWNER_NOTE = 'Number the sections 1 to 5'


async def _empty_workflow_stream(*_args, **_kwargs):
    if False:
        yield {}


def build_feature(tmp_path, sent_reports=None):
    """A TasksFeature on a throwaway brain; reports are appended to `sent_reports`."""
    brain = tmp_path / 'brain'
    brain.mkdir(exist_ok=True)

    async def record_report(*args, **kwargs):
        if sent_reports is not None:
            sent_reports.append((args, kwargs))
        return True

    deps = TasksDeps(
        brain_root=lambda name: str(brain),
        atomic_write_text=lambda path, text: None,
        execute_workflow=_empty_workflow_stream,
        workflows_dir=lambda name: brain / 'workflows',
        build_system_prompt=lambda name: '',
        aux_model=lambda: None,
        safe_tools=['Read', 'Write', 'Edit', 'Glob', 'Grep', 'LS'],
        state_dir=tmp_path / 'state',
        report=record_report,
    )
    return TasksFeature(deps), str(brain)


def queue_job(feature, brain, acceptance=None, max_attempts=None, needs_approval=False):
    extra = {'max_attempts': max_attempts} if max_attempts else {}
    task_id = feature.store.enqueue(
        feature._ensure(brain),
        'Report',
        'write report.md',
        capability='files',
        status='ready',
        needs_approval=needs_approval,
        dedupe_title=False,
        **extra,
    )
    if acceptance:
        # Criteria live in the metadata column; write them straight in.
        store = feature.store
        with store._lock:
            store._db.execute(
                'UPDATE tasks SET metadata_json=? WHERE id=?',
                (json.dumps({'acceptance': acceptance}), task_id),
            )
            store._db.commit()
    return task_id


def script_checker(feature, verdicts):
    """Make the acceptance checker return the given verdicts, one per run, in order."""
    pending = list(verdicts)
    feature._base_cli = lambda *args, **kwargs: object()

    async def answer_next(cli, prompt):
        return json.dumps(pending.pop(0)), '', []

    feature._query = answer_next


def run_worker_once(feature, task_id, execute):
    """Claim the job, let `execute` stand in for the worker, return the stored task."""
    feature._execute = execute

    async def claim_and_wait():
        assert await feature._claim_and_spawn(task_id)
        await feature._workers[task_id]
        for timer in list(feature._hen_bao.values()):
            timer.cancel()
        return feature.store.get_task(task_id)

    return asyncio.run(claim_and_wait())


def worker_returning(text):
    async def execute(task):
        return text, '', False, {}

    return execute


def park_as_failed(feature, brain, needs_approval=False):
    """Queue a job and move it straight to `acceptance_failed`, as after two misses."""
    task_id = queue_job(feature, brain, ['a'], needs_approval=needs_approval)
    store = feature.store
    assert store.claim(task_id, 'w')
    parked = store.acceptance_failed(
        task_id,
        'w',
        'Only 2 sections',
        result='Wrote a.md',
        metadata={'acceptance': ['a'], 'acceptance_fixes': 1},
        needs_approval=needs_approval,
    )
    assert parked['block_kind'] == ACCEPTANCE_FAILED
    return task_id


def resolve(feature, task_id, choice, brain, **kwargs):
    return asyncio.run(feature.resolve_acceptance(task_id, choice, brain=brain, **kwargs))


def load_task_plugin():
    spec = importlib.util.spec_from_file_location('naota_task_plugin_acceptance', TASK_PLUGIN_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# The automatic fix round ----------------------------------------------------


def test_first_miss_goes_back_to_the_worker_with_the_reason(tmp_path):
    sent_reports = []
    feature, brain = build_feature(tmp_path, sent_reports)
    task_id = queue_job(feature, brain, [CRITERION], max_attempts=1)
    script_checker(feature, [{'pass': False, 'missing': FIRST_MISS}])
    seen_by_worker = []

    async def execute(task):
        seen_by_worker.append(TasksFeature._hoi_dap(task))
        return 'Wrote report.md.', '', False, {}

    task = run_worker_once(feature, task_id, execute)

    # Back in the queue with a clean slate, not blocked and not counted as an attempt.
    assert task['status'] == 'ready', task['status']
    assert task['block_kind'] == '' and task['attempts'] == 0
    latest_qa = task['metadata']['qa'][-1]
    assert latest_qa['kind'] == 'acceptance_fix' and FIRST_MISS in latest_qa['q']
    assert task['metadata']['acceptance_fixes'] == 1
    assert not sent_reports
    # The next run's prompt carries the verdict and what was produced last time.
    prompt_block = TasksFeature._hoi_dap(task)
    expected_parts = ('CHƯA ĐẠT', FIRST_MISS, 'Wrote report.md')
    assert all(part in prompt_block for part in expected_parts), prompt_block


def test_second_miss_waits_for_the_owner_without_a_question(tmp_path):
    sent_reports = []
    feature, brain = build_feature(tmp_path, sent_reports)
    task_id = queue_job(feature, brain, [CRITERION], max_attempts=1)
    script_checker(
        feature,
        [{'pass': False, 'missing': FIRST_MISS}, {'pass': False, 'missing': SECOND_MISS}],
    )
    execute = worker_returning('Wrote report.md.')

    assert run_worker_once(feature, task_id, execute)['status'] == 'ready'
    task = run_worker_once(feature, task_id, execute)

    assert task['status'] == 'blocked' and task['block_kind'] == ACCEPTANCE_FAILED, (
        task['status'],
        task['block_kind'],
    )
    assert task['block_reason'] == SECOND_MISS
    assert task['metadata']['acceptance_check'] == 'failed'
    # No question is pending, yet the job still counts as waiting on the owner.
    assert TasksFeature._cau_hoi_dang_cho(task) == ''
    assert TaskStore.waits_for_owner(task)
    assert len(sent_reports) == 1
    report_args, report_kwargs = sent_reports[0]
    assert report_kwargs['viec']['status'] == 'kiem' and SECOND_MISS in report_args[1]


def test_a_pass_after_the_fix_round_is_done(tmp_path):
    feature, brain = build_feature(tmp_path)
    task_id = queue_job(feature, brain, ['report.md exists'])
    script_checker(
        feature, [{'pass': False, 'missing': 'no report.md'}, {'pass': True, 'missing': ''}]
    )
    execute = worker_returning('Wrote report.md.')

    run_worker_once(feature, task_id, execute)
    task = run_worker_once(feature, task_id, execute)
    assert task['status'] == 'done' and task['metadata']['acceptance_check'] == 'ai'


def test_a_worker_that_says_it_could_not_finish_goes_straight_to_the_owner(tmp_path):
    # An admitted failure skips the retry: there is nothing for the worker to correct.
    feature, brain = build_feature(tmp_path)
    task_id = queue_job(feature, brain)
    admission = 'Chạy thử chưa xong. 3 bước ảnh không chạy được vì thiếu công cụ ảnh.'

    task = run_worker_once(feature, task_id, worker_returning(admission))
    assert task['status'] == 'blocked' and task['block_kind'] == ACCEPTANCE_FAILED
    assert 'chưa xong' in task['block_reason']


# The owner's two buttons ----------------------------------------------------


def test_owner_fix_sends_it_back_with_fresh_attempts(tmp_path):
    feature, brain = build_feature(tmp_path)
    task_id = park_as_failed(feature, brain)

    outcome = resolve(feature, task_id, 'fix', brain)
    assert outcome['ok'] and outcome['status'] == 'ready', outcome

    task = feature.store.get_task(task_id)
    meta = task['metadata']
    assert task['attempts'] == 0 and task['block_kind'] == ''
    assert meta['qa'][-1]['kind'] == 'acceptance_fix' and 'Only 2 sections' in meta['qa'][-1]['q']
    assert meta['acceptance_fixes'] == 1
    assert 'acceptance_check' not in meta


def test_owner_accept_closes_it_as_done_or_back_to_review(tmp_path):
    feature, brain = build_feature(tmp_path)
    task_id = park_as_failed(feature, brain)

    outcome = resolve(feature, task_id, 'accept', brain)
    assert outcome['ok'] and outcome['status'] == 'done', outcome
    task = feature.store.get_task(task_id)
    assert task['metadata']['acceptance_check'] == 'accepted' and task['result'] == 'Wrote a.md'

    # A job that needs approval goes to review instead of done.
    review_id = park_as_failed(feature, brain, needs_approval=True)
    assert resolve(feature, review_id, 'accept', brain)['status'] == 'review'


def test_resolve_refuses_other_jobs_and_unknown_choices(tmp_path):
    feature, brain = build_feature(tmp_path)
    task_id = park_as_failed(feature, brain)
    assert not resolve(feature, task_id, 'maybe', brain)['ok']

    healthy_id = queue_job(feature, brain)
    assert not resolve(feature, healthy_id, 'accept', brain)['ok']
    assert feature.store.get_task(healthy_id)['status'] == 'ready'


def test_owner_fix_with_a_note_reaches_the_redo(tmp_path):
    # Previously "fix" passed on only the checker's reason. The owner's note is
    # now stored as a follow-up in the very same write, so the dispatcher can
    # never pick the redo up before the note is there.
    feature, brain = build_feature(tmp_path)
    task_id = park_as_failed(feature, brain)

    outcome = resolve(feature, task_id, 'fix', brain, note=OWNER_NOTE)
    assert outcome['ok'] and outcome['status'] == 'ready', outcome

    task = feature.store.get_task(task_id)
    fix_entry, note_entry = task['metadata']['qa'][-2:]
    assert fix_entry['kind'] == 'acceptance_fix' and 'Only 2 sections' in fix_entry['q']
    assert note_entry['kind'] == 'followup' and note_entry['a'] == OWNER_NOTE
    assert note_entry['progress'] == 'Wrote a.md'
    event_types = [ev['event_type'] for ev in feature.store.list_events(task_id, 20)]
    assert 'acceptance_fix' in event_types and 'followup' in event_types

    script_checker(feature, [{'pass': True, 'missing': ''}])
    seen_by_worker = []

    async def execute(task):
        seen_by_worker.append(TasksFeature._hoi_dap(task))
        return 'Wrote a.md with 5 sections.', '', False, {}

    finished = run_worker_once(feature, task_id, execute)
    assert finished['status'] == 'done', finished['status']
    redo_prompt = seen_by_worker[0]
    assert 'Only 2 sections' in redo_prompt and OWNER_NOTE in redo_prompt, seen_by_worker


def test_accept_ignores_a_note_and_a_blank_note_adds_nothing(tmp_path):
    feature, brain = build_feature(tmp_path)

    accepted_id = park_as_failed(feature, brain)
    assert resolve(feature, accepted_id, 'accept', brain, note='ignored')['ok']
    qa_log = feature.store.get_task(accepted_id)['metadata'].get('qa') or []
    assert not any(entry.get('kind') == 'followup' for entry in qa_log)

    blank_note_id = park_as_failed(feature, brain)
    assert resolve(feature, blank_note_id, 'fix', brain, note='   ')['ok']
    latest_qa = feature.store.get_task(blank_note_id)['metadata']['qa'][-1]
    assert latest_qa['kind'] == 'acceptance_fix'


def test_a_followup_gives_the_job_a_new_fix_round(tmp_path):
    feature, brain = build_feature(tmp_path)
    task_id = park_as_failed(feature, brain)
    assert asyncio.run(feature.followup(task_id, 'Use 5 sections', brain=brain))['ok']
    meta = feature.store.get_task(task_id)['metadata']
    assert 'acceptance_fixes' not in meta and 'acceptance_check' not in meta


def test_old_question_cards_move_to_the_new_state_on_start(tmp_path):
    # Cards written by older builds stored the checker's verdict as a question.
    # Reopening the store must migrate those, and only those.
    feature, brain = build_feature(tmp_path)
    store = feature.store

    legacy_id = queue_job(feature, brain)
    assert store.claim(legacy_id, 'w')
    store.ask(legacy_id, 'w', 'Chưa đạt điều kiện hoàn thành: phần X đánh số chưa khớp')

    genuine_id = queue_job(feature, brain)
    assert store.claim(genuine_id, 'w2')
    store.ask(genuine_id, 'w2', 'Bạn muốn gửi cho nhóm nào?')

    db_path = store.path
    store.close()
    reopened = TaskStore(db_path)
    assert reopened.get_task(legacy_id)['block_kind'] == ACCEPTANCE_FAILED
    assert reopened.get_task(genuine_id)['block_kind'] == 'needs_input'
    reopened.close()


# Wiring ---------------------------------------------------------------------

I18N_KEYS = (
    'viec.st_kiem',
    'nv.acc.cap',
    'nv.a.accfix',
    'nv.a.accok',
    'nv.ok.accfix',
    'nv.ok.accok',
)


def test_route_and_dashboard_are_wired():
    server_src = (SERVER / 'tasks.py').read_text(encoding='utf-8')
    assert "'/kanban/task/acceptance'" in server_src

    page_js = (ROOT / 'dashboard' / 'tasks.js').read_text(encoding='utf-8')
    # A failed acceptance check counts as "waiting for the owner" (either quote style, any name).
    assert re.search(r"(\w+) === (['\"])acceptance_failed\2", page_js)
    assert '/kanban/task/acceptance' in page_js
    assert 'data-act="accfix"' in page_js and 'data-act="accok"' in page_js

    for lang in ('vi', 'en'):
        i18n_file = ROOT / 'dashboard' / 'i18n' / f'{lang}.json'
        strings = json.loads(i18n_file.read_text(encoding='utf-8'))
        for key in I18N_KEYS:
            assert strings.get(key), (lang, key)
    assert ts_mod.ACCEPTANCE_AUTO_FIXES == 1


# The naota_task chat tool ---------------------------------------------------


def test_chat_tool_accepts_or_fixes_a_failed_job(tmp_path, monkeypatch):
    import tasks as tasks_mod

    feature, brain = build_feature(tmp_path)
    monkeypatch.setattr(tasks_mod, 'current', lambda: feature)
    plugin = load_task_plugin()

    class ToolContext:
        vault_root = brain

    def call_tool(args):
        return asyncio.run(plugin._chay(args, ToolContext()))

    def status_of(task_id):
        return feature.store.get_task(task_id)['status']

    assert 'Không có việc nào' in call_tool({'op': 'accept'})

    first = park_as_failed(feature, brain)
    listing = call_tool({'op': 'list'})
    assert 'MÁY TỰ KIỂM CHƯA QUA' in listing and 'Only 2 sections' in listing

    # With exactly one failed job, accept needs no id.
    reply = call_tool({'op': 'accept'})
    assert reply.startswith('Đã chấp nhận kết quả của việc ' + first), reply
    assert status_of(first) == 'done'

    # With two, fix without an id refuses and names both candidates.
    second = park_as_failed(feature, brain)
    third = park_as_failed(feature, brain)
    reply = call_tool({'op': 'fix'})
    assert reply.startswith('ERROR') and second in reply and third in reply
    reply = call_tool({'op': 'fix', 'id': second})
    assert reply.startswith('Đã trả việc ' + second), reply
    assert status_of(second) == 'ready' and status_of(third) == 'blocked'
    assert call_tool({'op': 'accept', 'id': first}).startswith('ERROR')

    # An extra instruction from the owner travels with "fix" into the redo.
    reply = call_tool({'op': 'fix', 'id': third, 'note': 'Keep the intro short'})
    assert reply.startswith('Đã trả việc ' + third) and 'lời dặn thêm' in reply, reply
    latest_qa = feature.store.get_task(third)['metadata']['qa'][-1]
    assert latest_qa['kind'] == 'followup' and latest_qa['a'] == 'Keep the intro short'
    assert 'Keep the intro short' in TasksFeature._hoi_dap(feature.store.get_task(third))


def test_chat_tool_schema_offers_note_and_cancel():
    plugin = load_task_plugin()
    registered = {}

    class RecordingRegistry:
        def register_tool(self, name, desc, fn, schema=None, **kw):
            registered[name] = (desc, schema, kw)

    plugin.register(RecordingRegistry())
    description, schema, options = registered['naota_task']
    properties = schema['properties']
    assert 'cancel' in properties['op']['enum'] and 'note' in properties and 'reason' in properties
    assert 'op=cancel' in description and options.get('min_mode') == 'safe'


def test_failed_check_notice_says_the_pick_can_be_made_in_chat(tmp_path):
    sent_reports = []
    feature, brain = build_feature(tmp_path, sent_reports)
    task_id = park_as_failed(feature, brain)
    asyncio.run(feature._report(feature.store.get_task(task_id)))
    notice = sent_reports[-1][0][1]
    assert 'chấp nhận' in notice and 'sửa lại' in notice and task_id in notice


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('skipped: pytest is not installed')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
