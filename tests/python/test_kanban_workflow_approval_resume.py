"""Approving a workflow step on the Tasks page continues the run from where it stopped.

    python tests/python/test_kanban_workflow_approval_resume.py

The owner on 17/11/2026: "SAO TÔI DUYỆT RỒI MÀ CỨ BÁO DUYỆT LẠI HOÀI VẬY". A
workflow job on the Kanban board halts at an approval step. Answering it used
to restart the workflow at step one with the answer added to the brief, and
step one leads right back to the same approval, so every "Duyệt" opened a
fresh run that asked once more (one job ran six times in a single afternoon).
A plain approval now resumes the halted run; a request for changes still
starts over, carrying the answer.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
from pathlib import Path

from tasks import TasksDeps
from tasks import TasksFeature
from tasks import la_loi_duyet

WORKFLOW_SLUG = 'san-xuat-clip-sky'
WAIT_POINT = {'task_id': 'wft_1', 'node': 'duyet-content', 'code': 'ABC123'}


def _write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def build_feature(tmp_path, engine_calls, resume=True, resume_works=True, resume_stops_again=False):
    """A feature whose workflow engine is scripted; every call is logged in `engine_calls`.

    A fresh run always stops at the approval step. A resume either fails, stops
    again on a code mismatch, or finishes, depending on the flags.
    """
    brain = tmp_path / 'brain'
    brain.mkdir(parents=True, exist_ok=True)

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
            return
        if resume_stops_again:
            yield {
                'type': 'wait_user',
                'node': node,
                'task_id': task_id,
                'reason': 'confirmation_code_mismatch',
            }
            return
        yield {'type': 'resume', 'reused': 2}
        yield {'type': 'step_start', 'node': 'dung-clip'}
        yield {'type': 'done', 'result': 'Đã qua mốc duyệt, chạy xong.'}

    deps = TasksDeps(
        brain_root=lambda vault: str(brain),
        atomic_write_text=_write_file,
        execute_workflow=run_workflow,
        workflows_dir=lambda name: Path(brain) / 'workflows',
        build_system_prompt=lambda name: 'system',
        aux_model=lambda: None,
        safe_tools=['Read', 'Write'],
        state_dir=tmp_path / 'state',
        scheduler_brains=lambda: [str(brain)],
        execute_workflow_resume=resume_workflow if resume else None,
    )
    return TasksFeature(deps), str(brain)


async def halt_at_approval(feature, brain):
    """Queue a workflow job and run it once so it waits at the approval step, as on the
    owner's board."""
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
    """Halt at the gate, give `reply`, run the job again.

    Returns (the store's answer outcome, the rerun's (result, error, needs_input, meta)).
    """

    async def flow():
        task_id = await halt_at_approval(feature, brain)
        answered = feature.store.answer(task_id, reply)
        rerun = await feature._execute(feature.store.get_task(task_id))
        return answered, rerun

    return asyncio.run(flow())


def call_kinds(engine_calls):
    return [call[0] for call in engine_calls]


def test_plain_approval_resumes_instead_of_starting_again(tmp_path):
    engine_calls = []
    feature, brain = build_feature(tmp_path, engine_calls)

    (updated, error_text), rerun = answer_and_rerun(feature, brain, 'Duyệt V006.')
    assert updated and not error_text
    result, error, needs_input, _meta = rerun

    assert engine_calls[0][0] == 'run'
    assert engine_calls[1] == (
        'resume',
        WORKFLOW_SLUG,
        WAIT_POINT['task_id'],
        WAIT_POINT['node'],
        WAIT_POINT['code'],
    )
    # And no second fresh run after it.
    assert len(engine_calls) == 2, engine_calls
    assert not needs_input and not error
    assert 'chạy xong' in result


def test_change_request_still_starts_again_with_the_answer(tmp_path):
    engine_calls = []
    feature, brain = build_feature(tmp_path, engine_calls)
    answer_and_rerun(feature, brain, 'Chưa duyệt V004. Lập V005 đổi màu cyan.')
    assert call_kinds(engine_calls) == ['run', 'run']
    # The second run's brief carries the requested change.
    assert 'Lập V005 đổi màu cyan' in engine_calls[1][2]


def test_resume_that_cannot_pick_up_falls_back_to_the_old_path(tmp_path):
    engine_calls = []
    feature, brain = build_feature(tmp_path, engine_calls, resume_works=False)
    _answered, (_result, error, needs_input, _meta) = answer_and_rerun(feature, brain, 'duyệt')
    assert call_kinds(engine_calls) == ['run', 'resume', 'run']
    # The job is still waiting on the owner rather than ending with nothing.
    assert needs_input and not error


def test_without_resume_wired_the_old_path_is_kept(tmp_path):
    engine_calls = []
    feature, brain = build_feature(tmp_path, engine_calls, resume=False)
    answer_and_rerun(feature, brain, 'Duyệt')
    assert call_kinds(engine_calls) == ['run', 'run']


def test_resume_that_stops_again_keeps_the_confirmation_code(tmp_path):
    engine_calls = []
    feature, brain = build_feature(tmp_path, engine_calls, resume_stops_again=True)
    _answered, (_result, _error, _needs_input, meta) = answer_and_rerun(feature, brain, 'ok')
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


def test_what_counts_as_a_plain_approval():
    for reply in PLAIN_APPROVALS:
        assert la_loi_duyet(reply), reply
    # Negations, questions and approvals that come with edits are not plain approvals.
    for reply in NOT_APPROVALS:
        assert not la_loi_duyet(reply), reply


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
