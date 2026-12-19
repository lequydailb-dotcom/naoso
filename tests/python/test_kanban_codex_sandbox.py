"""A write refused by Codex's sandbox is a fault in the environment, not a question for the owner.

    python tests/run.py kanban_codex_sandbox

What went wrong: on Windows Codex quietly downgraded `--sandbox workspace-write` to
`read-only`. A background job at `auto` then could not save its result, the worker stopped
with [[NEEDS_INPUT]] about that, and the job waited under "waiting for your answer" even though
no answer could fix it. The sandbox itself was repaired in claude_cli (windows.sandbox, see
test_codex_windows_sandbox); this file is the safety net under that repair. Such a run ends
blocked as `sandbox` with a note on what to change, and nobody is asked anything.

Kept true here:
  1. Codex at auto whose question reports the refused write: blocked as `sandbox`, no question
     stored, no retry.
  2. Identical text from another engine, or from Codex at `suggest` (read-only by design):
     still a question.
  3. A normal Codex question: still a question.
  4. Questions that only look similar (a payment gateway "sandbox", a view-only Google Sheet):
     still questions.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
from contextlib import contextmanager
from pathlib import Path

import aux_engine
from tasks import SANDBOX_BLOCK_KIND
from tasks import TasksDeps
from tasks import TasksFeature
from tasks import sandbox_refused

NEEDS_INPUT = '[[NEEDS_INPUT]]'
WRITE_REFUSED = (
    'Đã soạn nội dung báo cáo.\n[[NEEDS_INPUT]] Không ghi được reports/bao-cao.md: sandbox đang read-only '
    '(Access is denied). Anh muốn em lưu ở đâu?'
)
SHEET_READ_ONLY = '[[NEEDS_INPUT]] Google Sheet đang chỉ đọc, anh cấp quyền sửa cho em nhé?'
CODEX_FULL = {'provider': aux_engine.CODEX, 'execution_mode': 'full'}


def save_text(path, text):
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(text, encoding='utf-8')


async def no_workflow_events(*_args, **_kwargs):
    return
    yield {}


async def report_delivered(chat_id, text, **kwargs):
    return True


@contextmanager
def scratch_board(tmp_path):
    """A tasks feature over a scratch brain; its store is closed after the test."""
    brain = tmp_path / 'Brain'
    brain.mkdir(exist_ok=True)
    feature = TasksFeature(
        TasksDeps(
            brain_root=lambda value: str(brain),
            atomic_write_text=save_text,
            execute_workflow=no_workflow_events,
            workflows_dir=lambda name: brain / 'workflows',
            build_system_prompt=lambda name: 'system',
            aux_model=lambda: None,
            safe_tools=['Read', 'Write'],
            state_dir=tmp_path / 'state',
            scheduler_brains=lambda: [str(brain)],
            report=report_delivered,
        )
    )
    yield feature, brain
    feature.store.close()


def finish_job_with(board, worker_output, provider, mode):
    """Queue one report job, have a stub worker answer `worker_output`, return the stored task."""
    feature, brain = board
    label = f'{provider} {mode}'
    task_id = feature.store.enqueue(
        feature._ensure(str(brain)),
        f'Viết báo cáo {label}',
        f'ghi báo cáo {label} vào reports/',
        capability='files',
        status='ready',
    )
    meta = {'provider': provider, 'execution_mode': mode}

    async def stub_worker(task):
        return worker_output, '', NEEDS_INPUT in worker_output, meta

    feature._execute = stub_worker
    claimed = feature.store.claim(task_id, 'w-test')
    assert claimed
    asyncio.run(feature._run_worker(claimed, 'w-test'))
    return feature.store.get_task(task_id)


def test_codex_write_refusal_blocks_on_sandbox_without_asking(tmp_path):
    with scratch_board(tmp_path) as board:
        task = finish_job_with(board, WRITE_REFUSED, aux_engine.CODEX, 'auto')
    assert task['status'] == 'blocked' and task['block_kind'] == SANDBOX_BLOCK_KIND, task
    # The block reason points the owner at what to change.
    assert 'sandbox' in task['block_reason'] and 'config.toml' in task['block_reason']
    assert not (task.get('metadata') or {}).get('qa'), 'no question for the owner is stored'


def test_same_text_from_other_engines_or_suggest_mode_still_asks(tmp_path):
    with scratch_board(tmp_path) as board:
        from_other_engine = finish_job_with(board, WRITE_REFUSED, 'anthropic-api', 'auto')
        deliberately_read_only = finish_job_with(board, WRITE_REFUSED, aux_engine.CODEX, 'suggest')
    assert from_other_engine['block_kind'] == 'needs_input'
    assert deliberately_read_only['block_kind'] == 'needs_input'


def test_plain_codex_question_still_asks(tmp_path):
    question = f'{NEEDS_INPUT} Gửi báo cáo cho anh Minh hay chị Lan?'
    with scratch_board(tmp_path) as board:
        task = finish_job_with(board, question, aux_engine.CODEX, 'full')
    assert task['block_kind'] == 'needs_input', task

    assert not sandbox_refused(CODEX_FULL, 'Gửi cho ai?')
    # A refused write is recognised in its Linux wording and in its Windows wording.
    assert sandbox_refused(CODEX_FULL, 'touch reports/a.md: Read-only file system')
    assert sandbox_refused(
        CODEX_FULL, 'Không ghi được file vì sandbox chặn ghi (Access is denied).'
    )


def test_questions_that_merely_resemble_a_refusal_still_ask(tmp_path):
    """Raised in review of the first draft: "sandbox" alone, or "read-only" alone, can be a
    genuine question for the owner."""
    resembling = (
        f'{NEEDS_INPUT} Chạy thử trên sandbox của PayOS hay production luôn?',
        SHEET_READ_ONLY,
        f'{NEEDS_INPUT} API Google báo permission denied, anh cấp quyền tài khoản dịch vụ?',
    )
    for question in resembling:
        assert not sandbox_refused(CODEX_FULL, question), question

    with scratch_board(tmp_path) as board:
        task = finish_job_with(board, SHEET_READ_ONLY, aux_engine.CODEX, 'auto')
    assert task['block_kind'] == 'needs_input', task


if __name__ == '__main__':
    import sys

    if importlib.util.find_spec('pytest') is None:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    import pytest

    sys.exit(pytest.main([__file__, '-q']))
