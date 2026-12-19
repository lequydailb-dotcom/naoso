"""Approving a workflow step on the Tasks page picks the run up where it halted.

    python tests/python/test_kanban_workflow_approval_resume.py

The owner wrote on 17/11/2026: "SAO TÔI DUYỆT RỒI MÀ CỨ BÁO DUYỆT LẠI HOÀI VẬY". A workflow job on
the Kanban board halts at its approval step. Replying used to start the workflow over from step one
with the reply tacked onto the brief, and step one leads straight back to that same approval, so
each "Duyệt" opened a new run that asked again (a single job ran six times one afternoon). Now a
plain approval resumes the halted run, while a request for changes still starts over and carries
the reply along.
"""

import _paths  # noqa: F401  (puts server/ on sys.path before the server imports below)
import asyncio
import importlib.util
from pathlib import Path

from tasks import TasksDeps
from tasks import TasksFeature
from tasks import la_loi_duyet

WORKFLOW_SLUG = 'san-xuat-clip-sky'
WAIT_POINT = {'task_id': 'wft_1', 'node': 'duyet-content', 'code': 'ABC123'}


def write_text_file(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def scripted_engine(engine_calls, resume_works, resume_stops_again):
    """Return (run, resume) fakes for the workflow engine that log each call to `engine_calls`.

    A fresh run always halts at the approval step. A resume fails, halts again on a code
    mismatch, or finishes, depending on the two flags.
    """

    async def run_workflow(_brain, slug, input='', tools=None, **_kwargs):
        engine_calls.append(('run', slug, input))
        yield {'type': 'start'}
        yield {'type': 'step_start', 'node': 'content'}
        yield {
            'type': 'wait_user',
            'node': WAIT_POINT['node'],
            'code': WAIT_POINT['code'],
            'task_id': WAIT_POINT['task_id'],
            'prompt': 'DUYỆT CONTENT',
        }

    async def resume_workflow(
        _brain, slug, task_id, node, code, tools=None, mode=None, source='other'
    ):
        engine_calls.append(('resume', slug, task_id, node, code))
        if not resume_works:
            yield {'type': 'error', 'content': 'This task was not found or cannot be resumed.'}
        elif resume_stops_again:
            yield {
                'type': 'wait_user',
                'node': node,
                'task_id': task_id,
                'reason': 'confirmation_code_mismatch',
            }
        else:
            yield {'type': 'resume', 'reused': 2}
            yield {'type': 'step_start', 'node': 'dung-clip'}
            yield {'type': 'done', 'result': 'Đã qua mốc duyệt, chạy xong.'}

    return run_workflow, resume_workflow


def build_feature(tmp_path, engine_calls, resume=True, resume_works=True, resume_stops_again=False):
    brain = tmp_path / 'brain'
    brain.mkdir(parents=True, exist_ok=True)
    brain_dir = str(brain)
    run_workflow, resume_workflow = scripted_engine(engine_calls, resume_works, resume_stops_again)
    feature = TasksFeature(
        TasksDeps(
            brain_root=lambda _vault: brain_dir,
            atomic_write_text=write_text_file,
            execute_workflow=run_workflow,
            workflows_dir=lambda _name: brain / 'workflows',
            build_system_prompt=lambda _name: 'system',
            aux_model=lambda: None,
            safe_tools=['Read', 'Write'],
            state_dir=tmp_path / 'state',
            scheduler_brains=lambda: [brain_dir],
            execute_workflow_resume=resume_workflow if resume else None,
        )
    )
    return feature, brain_dir


async def halt_at_approval(feature, brain):
    """Queue a workflow job and run it once, leaving it at the approval step the way it sat on
    the owner's board."""
    store = feature.store
    task_id = store.enqueue(
        feature._ensure(brain),
        'SKY tập 0',
        'chạy quy trình',
        capability='files',
        status='ready',
        route=f'wf:{WORKFLOW_SLUG}',
    )
    result, error, needs_input, meta = await feature._execute(store.get_task(task_id))
    assert needs_input and not error
    assert store.claim(task_id, 'w')
    store.ask(
        task_id,
        'w',
        "Workflow dừng chờ duyệt bước 'duyet-content'",
        result=result,
        qa_extra={'wf_wait': meta['wf_wait']},
    )
    return task_id


def answer_and_rerun(feature, brain, reply):
    """Halt at the approval, reply with `reply`, then run the job again.

    Returns (what the store said to the reply, the rerun's (result, error, needs_input, meta)).
    """

    async def scenario():
        task_id = await halt_at_approval(feature, brain)
        reply_outcome = feature.store.answer(task_id, reply)
        second_run = await feature._execute(feature.store.get_task(task_id))
        return reply_outcome, second_run

    return asyncio.run(scenario())


def call_kinds(engine_calls):
    return [call[0] for call in engine_calls]


def test_a_plain_approval_resumes_rather_than_restarting(tmp_path):
    engine_calls = []
    feature, brain = build_feature(tmp_path, engine_calls)

    (updated, error_text), second_run = answer_and_rerun(feature, brain, 'Duyệt V006.')
    assert updated and not error_text
    result, error, needs_input, _meta = second_run

    assert engine_calls[0][0] == 'run'
    expected_resume = (
        'resume',
        WORKFLOW_SLUG,
        WAIT_POINT['task_id'],
        WAIT_POINT['node'],
        WAIT_POINT['code'],
    )
    assert engine_calls[1] == expected_resume
    # Nothing starts afresh after the resume.
    assert len(engine_calls) == 2, engine_calls
    assert not needs_input and not error
    assert 'chạy xong' in result


def test_asking_for_changes_still_restarts_with_the_reply(tmp_path):
    engine_calls = []
    feature, brain = build_feature(tmp_path, engine_calls)
    answer_and_rerun(feature, brain, 'Chưa duyệt V004. Lập V005 đổi màu cyan.')
    assert call_kinds(engine_calls) == ['run', 'run']
    # The brief of the second run includes the change that was asked for.
    assert 'Lập V005 đổi màu cyan' in engine_calls[1][2]


def test_a_resume_that_cannot_continue_falls_back_to_a_fresh_run(tmp_path):
    engine_calls = []
    feature, brain = build_feature(tmp_path, engine_calls, resume_works=False)
    _reply_outcome, second_run = answer_and_rerun(feature, brain, 'duyệt')
    _result, error, needs_input, _meta = second_run
    assert call_kinds(engine_calls) == ['run', 'resume', 'run']
    # The job keeps waiting for the owner instead of finishing empty-handed.
    assert needs_input and not error


def test_with_no_resume_hook_the_fresh_run_path_stays(tmp_path):
    engine_calls = []
    feature, brain = build_feature(tmp_path, engine_calls, resume=False)
    answer_and_rerun(feature, brain, 'Duyệt')
    assert call_kinds(engine_calls) == ['run', 'run']


def test_a_resume_that_halts_again_keeps_the_confirmation_code(tmp_path):
    engine_calls = []
    feature, brain = build_feature(tmp_path, engine_calls, resume_stops_again=True)
    _reply_outcome, second_run = answer_and_rerun(feature, brain, 'ok')
    meta = second_run[3]
    assert call_kinds(engine_calls) == ['run', 'resume']
    assert meta['wf_wait'] == {**WAIT_POINT, 'slug': WORKFLOW_SLUG}, meta


PLAIN_APPROVALS = (
    'Duyệt',
    'duyệt V006.',
    'Duyệt V006',
    'ok',
    'OK!',
    'Đồng ý',
    'đạt',
    'approve',
    'chạy tiếp',
)
NOT_APPROVALS = (
    'Chưa duyệt V004. Lập V005',
    'không duyệt',
    'duyệt nhưng sửa câu V06',
    'đừng duyệt',
    'Duyệt V006, đổi màu áo',
    'duyệt?',
    '',
    'Xem lại giúp anh',
    'ok but fix the logo',
)


def test_which_replies_count_as_a_plain_approval():
    for reply in PLAIN_APPROVALS:
        assert la_loi_duyet(reply), reply
    # A no, a question, or a yes that comes with edits is not a plain approval.
    for reply in NOT_APPROVALS:
        assert not la_loi_duyet(reply), reply


if __name__ == '__main__':
    import sys

    if importlib.util.find_spec('pytest') is None:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    import pytest

    sys.exit(pytest.main([__file__, '-q']))
