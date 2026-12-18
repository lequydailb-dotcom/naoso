"""When Codex's sandbox refuses a write, that is an environment fault, not a question for the owner.

    python tests/run.py kanban_codex_sandbox

The bug: on Windows Codex silently ran `--sandbox workspace-write` as
`read-only`. A background job at `auto` could not save its output, the worker
stopped with [[NEEDS_INPUT]] about it, and the job sat under "waiting for your
answer" although no answer could help. The sandbox itself was fixed in
claude_cli (windows.sandbox, see test_codex_windows_sandbox). This file is the
safety net beneath that fix: such a run is blocked as `sandbox` with a note on
what to change, and the owner is not asked anything.

Held in place:
  1. Codex at auto whose question says the write was refused: blocked as
     `sandbox`, nothing stored as a question, no retry.
  2. The same text from another engine, or from Codex at `suggest` (read-only
     on purpose): still a question.
  3. An ordinary question from Codex: still a question.
  4. Questions that merely resemble it (a payment gateway's "sandbox", a
     view-only Google Sheet): still questions.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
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


def _write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


async def _empty_workflow_stream(*_args, **_kwargs):
    if False:
        yield {}


async def _accept_report(chat_id, text, **kwargs):
    return True


def build_feature(tmp_path):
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
        report=_accept_report,
    )
    return TasksFeature(deps), brain


def run_job(feature, brain, worker_output, provider, mode):
    """Queue a report job, let a stub worker return `worker_output`, return the stored task."""
    task_id = feature.store.enqueue(
        feature._ensure(str(brain)),
        f'Viết báo cáo {provider} {mode}',
        f'ghi báo cáo {provider} {mode} vào reports/',
        capability='files',
        status='ready',
    )
    run_meta = {'provider': provider, 'execution_mode': mode}

    async def execute(task):
        return worker_output, '', NEEDS_INPUT in worker_output, run_meta

    feature._execute = execute
    claimed = feature.store.claim(task_id, 'w-test')
    assert claimed
    asyncio.run(feature._run_worker(claimed, 'w-test'))
    return feature.store.get_task(task_id)


def test_codex_sandbox_refusal_is_blocked_not_asked(tmp_path):
    feature, brain = build_feature(tmp_path)
    task = run_job(feature, brain, WRITE_REFUSED, aux_engine.CODEX, 'auto')
    assert task['status'] == 'blocked' and task['block_kind'] == SANDBOX_BLOCK_KIND, task
    # The reason tells the owner where to fix it.
    assert 'sandbox' in task['block_reason'] and 'config.toml' in task['block_reason']
    assert not (task.get('metadata') or {}).get('qa'), 'no question for the owner is stored'
    feature.store.close()


def test_other_engines_and_suggest_still_ask(tmp_path):
    feature, brain = build_feature(tmp_path)
    other_engine = run_job(feature, brain, WRITE_REFUSED, 'anthropic-api', 'auto')
    assert other_engine['block_kind'] == 'needs_input'
    read_only_by_choice = run_job(feature, brain, WRITE_REFUSED, aux_engine.CODEX, 'suggest')
    assert read_only_by_choice['block_kind'] == 'needs_input'
    feature.store.close()


def test_ordinary_codex_question_still_asks(tmp_path):
    feature, brain = build_feature(tmp_path)
    question = f'{NEEDS_INPUT} Gửi báo cáo cho anh Minh hay chị Lan?'
    task = run_job(feature, brain, question, aux_engine.CODEX, 'full')
    assert task['block_kind'] == 'needs_input', task

    assert not sandbox_refused(CODEX_FULL, 'Gửi cho ai?')
    # Both the Linux and the Windows wording of a refused write are recognised.
    assert sandbox_refused(CODEX_FULL, 'touch reports/a.md: Read-only file system')
    assert sandbox_refused(
        CODEX_FULL, 'Không ghi được file vì sandbox chặn ghi (Access is denied).'
    )
    feature.store.close()


def test_real_questions_that_only_look_alike_still_ask(tmp_path):
    """From review of the first draft: "sandbox" by itself, or "read-only" by itself, can be a
    perfectly real question for the owner."""
    look_alikes = (
        f'{NEEDS_INPUT} Chạy thử trên sandbox của PayOS hay production luôn?',
        SHEET_READ_ONLY,
        f'{NEEDS_INPUT} API Google báo permission denied, anh cấp quyền tài khoản dịch vụ?',
    )
    for question in look_alikes:
        assert not sandbox_refused(CODEX_FULL, question), question

    feature, brain = build_feature(tmp_path)
    task = run_job(feature, brain, SHEET_READ_ONLY, aux_engine.CODEX, 'auto')
    assert task['block_kind'] == 'needs_input', task
    feature.store.close()


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
