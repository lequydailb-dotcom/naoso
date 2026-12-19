"""The Kanban queue must not pretend: blank worker output is refused, and an
acceptance check that could not run is reported as unverified, never as a pass."""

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

REPORT_CRITERIA = ['report.md exists']
CHECKER_PASS = '{"pass": true, "missing": ""}'


def _write_text(target, content):
    file_path = Path(target)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(content, encoding='utf-8')


async def _empty_workflow(*_args, **_kwargs):
    # An async generator that never yields: nothing here routes to a workflow.
    return
    yield


def _worker_says(output):
    """A fake executor whose worker finishes with the given text and no error."""
    return lambda _task: asyncio.sleep(0, result=(output, '', False, {}))


def _checker_replies(reply_text, error_text=''):
    """A fake acceptance checker that always gives the same answer."""
    return lambda _cli, _prompt: asyncio.sleep(0, result=(reply_text, error_text, []))


class Harness:
    """A TasksFeature wired to a temp brain, with every report captured."""

    def __init__(self, tmp_path):
        brain_dir = tmp_path / 'brain'
        brain_dir.mkdir(exist_ok=True)
        self.brain = str(brain_dir)
        self.reports = []

        async def capture_report(*args, **kwargs):
            self.reports.append((args, kwargs))
            return True

        self.feature = TasksFeature(
            TasksDeps(
                state_dir=tmp_path / 'state',
                brain_root=lambda _brain: str(brain_dir),
                workflows_dir=lambda _brain: brain_dir / 'workflows',
                atomic_write_text=_write_text,
                execute_workflow=_empty_workflow,
                build_system_prompt=lambda _brain: '',
                aux_model=lambda: None,
                safe_tools=['Read', 'Write', 'Edit', 'Glob', 'Grep', 'LS'],
                report=capture_report,
            )
        )
        self.feature._base_cli = lambda *args, **kwargs: object()
        # The feature holds an asyncio.Lock per brain, and a lock first used on one
        # loop cannot be awaited on another. Calling asyncio.run() for every step
        # therefore broke at random on busy CI machines. Production has a single
        # loop, so the harness keeps one loop for the feature's whole life too.
        self.loop = asyncio.new_event_loop()

    def run(self, coroutine):
        return self.loop.run_until_complete(coroutine)

    def add_task(self, metadata=None, needs_approval=False):
        store = self.feature.store
        task_id = store.enqueue(
            self.feature._ensure(self.brain),
            'Job',
            'produce report.md',
            capability='files',
            status='ready',
            max_attempts=1,
            needs_approval=needs_approval,
            dedupe_title=False,
        )
        if metadata:
            with store._lock:
                store._db.execute(
                    'UPDATE tasks SET metadata_json=? WHERE id=?', (json.dumps(metadata), task_id)
                )
                store._db.commit()
        return task_id

    def run_task(self, task_id, executor):
        """Claim the task, let the worker finish, and return the stored row."""
        self.feature._execute = executor

        async def claim_and_wait():
            assert await self.feature._claim_and_spawn(task_id)
            pending_worker = self.feature._workers.get(task_id)
            # A quick worker can finish and unregister before we look it up.
            if pending_worker is not None:
                await pending_worker
            return self.feature.store.get_task(task_id)

        return self.run(claim_and_wait())

    def first_report(self):
        args, kwargs = self.reports[0]
        return args[1], kwargs

    def close(self):
        self.feature.store.close()


@pytest.fixture(autouse=True)
def _english_ui():
    token = localefmt.dat_ngon_ngu_yeu_cau('en')
    try:
        yield
    finally:
        localefmt.bo_ngon_ngu_yeu_cau(token)


def test_checker_pass_gives_a_green_tick(tmp_path):
    harness = Harness(tmp_path)
    task_id = harness.add_task({'acceptance': REPORT_CRITERIA})
    harness.feature._query = _checker_replies(CHECKER_PASS)
    task = harness.run_task(task_id, _worker_says('Wrote report.md.'))
    message, options = harness.first_report()
    assert task['status'] == 'done' and task['metadata']['acceptance_check'] == 'ai'
    assert (
        message.startswith('✅')
        and options['quiet'] is True
        and options['viec']['acceptance_check'] == 'ai'
    )
    assert TasksFeature._calm(task) == ''
    harness.close()


def test_blank_output_gets_one_retry_then_blocks_but_silent_is_fine(tmp_path):
    harness = Harness(tmp_path)
    task_id = harness.add_task({'acceptance': REPORT_CRITERIA})
    current = harness.feature.store.get_task(task_id)
    passed, reason, method = harness.run(harness.feature._check_acceptance(current, '  \n '))
    assert not passed and method == 'empty' and 'empty' in reason.lower()

    after_first = harness.run_task(task_id, _worker_says('  \t '))
    assert (
        after_first['status'] == 'ready'
        and after_first['metadata']['acceptance_fixes'] == 1
        and not harness.reports
    )
    after_second = harness.run_task(task_id, _worker_says(''))
    assert (
        after_second['status'] == 'blocked'
        and after_second['block_kind'] == ACCEPTANCE_FAILED
        and len(harness.reports) == 1
    )

    # A worker that deliberately answers [SILENT] has nothing to say: done, no new report.
    quiet_id = harness.add_task({'acceptance': REPORT_CRITERIA})
    quiet_task = harness.run_task(quiet_id, _worker_says('[SILENT]'))
    assert quiet_task['status'] == 'done' and quiet_task['metadata']['silent'] is True
    assert quiet_task['metadata']['acceptance_check'] == 'silent' and len(harness.reports) == 1
    harness.close()


@pytest.mark.parametrize('reply', [('', 'checker down'), ('not json', '')])
def test_broken_checker_is_reported_as_unverified(tmp_path, reply):
    harness = Harness(tmp_path)
    task_id = harness.add_task({'acceptance': REPORT_CRITERIA})
    reply_text, error_text = reply
    harness.feature._query = _checker_replies(reply_text, error_text)
    task = harness.run_task(task_id, _worker_says('Finished draft.'))
    message, options = harness.first_report()
    assert task['status'] == 'done' and task['metadata']['acceptance_check'] == 'unverified'
    assert (
        message.startswith('⚠') and not message.startswith('✅') and 'unverified' in message.lower()
    )
    assert options['quiet'] is True and options['viec']['acceptance_check'] == 'unverified'
    assert 'checker failed' in TasksFeature._calm(task).lower()
    harness.close()


def test_review_task_with_broken_checker_says_so(tmp_path):
    harness = Harness(tmp_path)
    task_id = harness.add_task({'acceptance': REPORT_CRITERIA}, needs_approval=True)
    harness.feature._query = _checker_replies('', 'checker down')
    task = harness.run_task(task_id, _worker_says('Draft ready for approval.'))
    message, options = harness.first_report()
    lowered = message.lower()
    assert task['status'] == 'review' and task['metadata']['acceptance_check'] == 'unverified'
    assert message.startswith('⚠') and not message.startswith('✅')
    assert 'review' in lowered and 'unverified' in lowered
    assert options['quiet'] is False and options['viec']['status'] == 'review'
    assert options['viec']['acceptance_check'] == 'unverified'
    review_note = TasksFeature._calm(task)
    done_note = TasksFeature._calm({**task, 'status': 'done'})
    assert 'review' in review_note.lower() and 'unverified' in review_note.lower()
    assert 'checker failed' in review_note.lower() and review_note != done_note
    harness.close()


def test_fixed_criteria_are_checked_even_without_a_specifier(tmp_path):
    harness = Harness(tmp_path)
    feature = harness.feature
    seen_prompts = []

    def recording_checker(verdict):
        async def checker(_cli, prompt):
            seen_prompts.append(prompt)
            return verdict, '', []

        return checker

    task_id = harness.add_task({FIXED_ACCEPTANCE: REPORT_CRITERIA})
    feature._query = recording_checker('{"pass": false, "missing": "report.md missing"}')

    # Direct execution consults the fixed criteria.
    harness.run(feature._execute(feature.store.get_task(task_id)))
    assert seen_prompts and 'report.md exists' in seen_prompts[0]
    seen_prompts.clear()

    # So does a normal claimed run, and the failed check asks for one fix.
    task = harness.run_task(task_id, _worker_says('Done.'))
    assert seen_prompts and 'report.md exists' in seen_prompts[0]
    assert task['status'] == 'ready' and task['metadata']['acceptance_fixes'] == 1

    # A review task left unverified can be verified again later.
    review_id = harness.add_task(needs_approval=True)
    assert feature.store.claim(review_id, 'w')
    feature.store.complete(
        review_id,
        'w',
        'Wrote report.md.',
        needs_approval=True,
        metadata={FIXED_ACCEPTANCE: REPORT_CRITERIA, 'acceptance_check': 'unverified'},
    )
    seen_prompts.clear()
    feature._query = recording_checker(CHECKER_PASS)

    async def verify_and_wait():
        outcome = await feature.verify(review_id, brain=harness.brain)
        if feature._verify_jobs:
            await asyncio.gather(*list(feature._verify_jobs))
        return outcome

    outcome = harness.run(verify_and_wait())
    assert outcome['ok'] and outcome['started']
    assert seen_prompts and 'report.md exists' in seen_prompts[0]
    rechecked = feature.store.get_task(review_id)
    assert rechecked['status'] == 'review' and rechecked['metadata']['acceptance_check'] == 'ai'
    harness.close()


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
