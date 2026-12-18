"""Kanban honesty: reject empty worker outputs and warn on unverified
acceptance."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-pr3-'))

import localefmt  # noqa: E402
import pytest  # noqa: E402
from task_store import ACCEPTANCE_FAILED  # noqa: E402
from tasks import FIXED_ACCEPTANCE, TasksDeps, TasksFeature  # noqa: E402


def _atomic_write(path, text):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding='utf-8')


async def _no_workflow(*_a, **_k):
    if False:
        yield {}


def _exec(text):
    return lambda _task: asyncio.sleep(0, result=(text, '', False, {}))


def _feature(tmp_path):
    brain = tmp_path / 'brain'
    brain.mkdir(exist_ok=True)
    posted_reports = []

    async def report(*a, **k):
        posted_reports.append((a, k))
        return True

    deps = TasksDeps(
        brain_root=lambda _b: str(brain),
        atomic_write_text=_atomic_write,
        execute_workflow=_no_workflow,
        workflows_dir=lambda _b: brain / 'workflows',
        build_system_prompt=lambda _b: '',
        aux_model=lambda: None,
        safe_tools=['Read', 'Write', 'Edit', 'Glob', 'Grep', 'LS'],
        state_dir=tmp_path / 'state',
        report=report,
    )
    board = TasksFeature(deps)
    board._base_cli = lambda *a, **k: object()
    # One event loop for the whole life of this feature.
    # TasksFeature keeps a per-brain asyncio.Lock (_asnapshot);
    # one first used on a loop cannot be awaited from another,
    # and a fresh asyncio.run() per step made this file fail at
    # random on a loaded CI runner ("Lock ... is bound to a
    # different event loop"). Production runs on one loop.
    board._test_loop = asyncio.new_event_loop()
    return board, str(brain), posted_reports


def _run(board, coro):
    return board._test_loop.run_until_complete(coro)


def _enqueue(board, brain, meta=None, needs_approval=False):
    task_id = board.store.enqueue(
        board._ensure(brain),
        'Job',
        'produce report.md',
        capability='files',
        status='ready',
        max_attempts=1,
        needs_approval=needs_approval,
        dedupe_title=False,
    )
    if meta:
        with board.store._lock:
            board.store._db.execute(
                'UPDATE tasks SET metadata_json=? WHERE id=?', (json.dumps(meta), task_id)
            )
            board.store._db.commit()
    return task_id


def _run_once(board, task_id, execute):
    board._execute = execute

    async def go():
        assert await board._claim_and_spawn(task_id)
        worker = board._workers.get(task_id)
        if worker is not None:  # a fast worker may already have finished and removed itself
            await worker
        return board.store.get_task(task_id)

    return _run(board, go())


@pytest.fixture(autouse=True)
def _english_ui():
    tok = localefmt.dat_ngon_ngu_yeu_cau('en')
    try:
        yield
    finally:
        localefmt.bo_ngon_ngu_yeu_cau(tok)


def test_verified_ai_pass_reports_green_check(tmp_path):
    board, brain, posted_reports = _feature(tmp_path)
    task_id = _enqueue(board, brain, {'acceptance': ['report.md exists']})
    board._query = lambda _cli, _p: asyncio.sleep(
        0, result=('{"pass": true, "missing": ""}', '', [])
    )
    task = _run_once(board, task_id, _exec('Wrote report.md.'))
    report_text, report_opts = posted_reports[0][0][1], posted_reports[0][1]
    assert task['status'] == 'done' and task['metadata']['acceptance_check'] == 'ai'
    assert (
        report_text.startswith('✅')
        and report_opts['quiet'] is True
        and report_opts['viec']['acceptance_check'] == 'ai'
    )
    assert TasksFeature._calm(task) == ''
    board.store.close()


def test_empty_output_retries_once_then_blocks_while_silent_stays_quiet(tmp_path):
    board, brain, posted_reports = _feature(tmp_path)
    task_id = _enqueue(board, brain, {'acceptance': ['report.md exists']})
    accepted, reason, detail = _run(
        board, board._check_acceptance(board.store.get_task(task_id), '  \n ')
    )
    assert not accepted and detail == 'empty' and 'empty' in reason.lower()

    first_run = _run_once(board, task_id, _exec('  \t '))
    assert (
        first_run['status'] == 'ready'
        and first_run['metadata']['acceptance_fixes'] == 1
        and not posted_reports
    )
    second_run = _run_once(board, task_id, _exec(''))
    assert (
        second_run['status'] == 'blocked'
        and second_run['block_kind'] == ACCEPTANCE_FAILED
        and len(posted_reports) == 1
    )

    silent_task_id = _enqueue(board, brain, {'acceptance': ['report.md exists']})
    silent_task = _run_once(board, silent_task_id, _exec('[SILENT]'))
    assert silent_task['status'] == 'done' and silent_task['metadata']['silent'] is True
    assert silent_task['metadata']['acceptance_check'] == 'silent' and len(posted_reports) == 1
    board.store.close()


@pytest.mark.parametrize('reply', [('', 'checker down'), ('not json', '')])
def test_checker_error_or_bad_json_warns_unverified(tmp_path, reply):
    board, brain, posted_reports = _feature(tmp_path)
    task_id = _enqueue(board, brain, {'acceptance': ['report.md exists']})
    board._query = lambda _cli, _p: asyncio.sleep(0, result=(reply[0], reply[1], []))
    task = _run_once(board, task_id, _exec('Finished draft.'))
    report_text, report_opts = posted_reports[0][0][1], posted_reports[0][1]
    assert task['status'] == 'done' and task['metadata']['acceptance_check'] == 'unverified'
    assert (
        report_text.startswith('⚠')
        and not report_text.startswith('✅')
        and 'unverified' in report_text.lower()
    )
    assert report_opts['quiet'] is True and report_opts['viec']['acceptance_check'] == 'unverified'
    assert 'checker failed' in TasksFeature._calm(task).lower()
    board.store.close()


def test_review_task_with_unverified_checker_warns_honestly(tmp_path):
    board, brain, posted_reports = _feature(tmp_path)
    task_id = _enqueue(board, brain, {'acceptance': ['report.md exists']}, needs_approval=True)
    board._query = lambda _cli, _p: asyncio.sleep(0, result=('', 'checker down', []))
    task = _run_once(board, task_id, _exec('Draft ready for approval.'))
    report_text, report_opts = posted_reports[0][0][1], posted_reports[0][1]
    assert task['status'] == 'review' and task['metadata']['acceptance_check'] == 'unverified'
    assert report_text.startswith('⚠') and not report_text.startswith('✅')
    assert 'review' in report_text.lower() and 'unverified' in report_text.lower()
    assert report_opts['quiet'] is False and report_opts['viec']['status'] == 'review'
    assert report_opts['viec']['acceptance_check'] == 'unverified'
    calm_review = TasksFeature._calm(task)
    calm_done = TasksFeature._calm({**task, 'status': 'done'})
    assert 'review' in calm_review.lower() and 'unverified' in calm_review.lower()
    assert 'checker failed' in calm_review.lower() and calm_review != calm_done
    board.store.close()


def test_fixed_acceptance_fallback_checked_without_specifier(tmp_path):
    board, brain, _ = _feature(tmp_path)
    task_id = _enqueue(board, brain, {FIXED_ACCEPTANCE: ['report.md exists']})
    seen_prompts = []

    async def query(_cli, prompt):
        seen_prompts.append(prompt)
        return '{"pass": false, "missing": "report.md missing"}', '', []

    board._query = query
    _run(board, board._execute(board.store.get_task(task_id)))
    assert seen_prompts and 'report.md exists' in seen_prompts[0]
    seen_prompts.clear()

    task = _run_once(board, task_id, _exec('Done.'))
    assert seen_prompts and 'report.md exists' in seen_prompts[0]
    assert task['status'] == 'ready' and task['metadata']['acceptance_fixes'] == 1

    verify_task_id = _enqueue(board, brain, needs_approval=True)
    assert board.store.claim(verify_task_id, 'w')
    board.store.complete(
        verify_task_id,
        'w',
        'Wrote report.md.',
        needs_approval=True,
        metadata={FIXED_ACCEPTANCE: ['report.md exists'], 'acceptance_check': 'unverified'},
    )
    seen_prompts.clear()

    async def verify_pass(_cli, prompt):
        seen_prompts.append(prompt)
        return '{"pass": true, "missing": ""}', '', []

    async def run_verify():
        verdict = await board.verify(verify_task_id, brain=brain)
        if board._verify_jobs:
            await asyncio.gather(*list(board._verify_jobs))
        return verdict

    board._query = verify_pass
    verdict = _run(board, run_verify())
    assert verdict['ok'] and verdict['started']
    assert seen_prompts and 'report.md exists' in seen_prompts[0]
    verified = board.store.get_task(verify_task_id)
    assert verified['status'] == 'review' and verified['metadata']['acceptance_check'] == 'ai'
    board.store.close()


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
