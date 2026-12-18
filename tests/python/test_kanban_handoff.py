"""Kanban: steps that only the owner can take go under "Left for you" instead of
failing the job forever.

From a field report: the specifier wrote done-criteria no worker could satisfy
("uploaded to Drive" for a 67.8 MB file, above the hub's 10 MB limit; "92 voice
lines listened to"; "DeepSeek's proof pass is in", which belongs to a different
job). Four finished jobs failed the check on every run, each time spending a
fix run and pinging the owner. Now:

- the specifier is told what the worker can actually reach, and keeps
  `acceptance` apart from a new `handoff` list;
- the worker is told the handoff steps are not its job;
- the checker may pass a job whose only misses are out of the worker's reach
  (with an explanation), moving those to handoff;
- the card and the chat report show "Left for you".

    python tests/python/test_kanban_handoff.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json

import aux_engine
from tasks import HANDOFF
from tasks import TasksDeps
from tasks import TasksFeature
from tasks import clean_lines
from tasks import merge_handoff

UPLOAD_STEP = 'Upload exports/deck.pptx (67.8 MB) to the Drive folder'
LISTEN_STEP = 'Listen to the 92 lines'
UPLOAD_TO_DRIVE = 'Upload exports/deck.pptx to Drive'


async def _empty_workflow_stream(*_args, **_kwargs):
    if False:
        yield {}


def build_feature(tmp_path, sent_reports=None):
    brain = tmp_path / 'brain'
    brain.mkdir(parents=True, exist_ok=True)
    sent_reports = sent_reports if sent_reports is not None else []

    async def record_report(*args, **kwargs):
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
    return TasksFeature(deps), brain


class CannedCli:
    """Answers every prompt with one fixed text."""

    def __init__(self, reply_text):
        self.reply_text = reply_text
        self.disallowed_tools = None

    def is_available(self):
        return True

    async def query(self, _prompt):
        yield {'type': 'final', 'content': self.reply_text}


def use_canned_model(feature, monkeypatch, reply_text, seen_prompts):
    """Run on a 'deepseek' engine that always replies `reply_text`; prompts go to `seen_prompts`."""
    monkeypatch.setattr(aux_engine, 'read_spec', lambda *a, **k: {'provider': 'deepseek'})
    feature._base_cli = lambda *a, **k: CannedCli(reply_text)
    real_query = feature._query

    async def capture_prompt(cli, prompt):
        seen_prompts.append(prompt)
        return await real_query(cli, prompt)

    feature._query = capture_prompt


def run_once(feature, task_id):
    async def claim_and_wait():
        assert await feature._claim_and_spawn(task_id)
        await feature._workers[task_id]
        return feature.store.get_task(task_id)

    return asyncio.run(claim_and_wait())


def test_clean_lines_and_merge():
    assert clean_lines('not a list') == []
    # Trims, drops blanks, duplicates and non-strings, folds newlines.
    assert clean_lines(['  a  ', '', 'a', {'x': 1}, 'b\n c']) == ['a', 'b c']
    assert merge_handoff(['a'], ['a', 'b']) == ['a', 'b']
    assert len(clean_lines([str(number) for number in range(50)])) == 10


# Specifier and worker --------------------------------------------------------


def test_specifier_is_told_what_the_worker_can_reach_and_returns_handoff(tmp_path, monkeypatch):
    feature, brain = build_feature(tmp_path)
    seen_prompts = []
    specifier_reply = {
        'intent': 'Make the deck',
        'capability': 'files',
        'execution_mode': 'auto',
        'acceptance': ['exports/deck.pptx exists'],
        'handoff': [UPLOAD_STEP, LISTEN_STEP],
    }
    use_canned_model(feature, monkeypatch, json.dumps(specifier_reply), seen_prompts)
    task = {
        'id': 't1',
        'brain_root': feature._ensure(str(brain)),
        'title': 'Deck',
        'intent': 'make the deck and upload it',
        'idempotency_key': '',
        'execution_mode': 'auto',
    }

    spec, error = asyncio.run(feature._specify(task))

    assert not error
    assert spec['acceptance'] == ['exports/deck.pptx exists']
    assert spec[HANDOFF] == [UPLOAD_STEP, LISTEN_STEP]
    prompt = seen_prompts[0]
    assert (
        'Engine: deepseek' in prompt and 'Shell (Bash): no' in prompt
    ), 'engine and shell are in the prompt'
    assert '"handoff"' in prompt and 'Never put such a step in acceptance' in prompt


def test_handoff_reaches_the_job_metadata_and_the_worker_prompt(tmp_path, monkeypatch):
    feature, brain = build_feature(tmp_path)

    async def fixed_spec(task):
        spec = {
            'intent': 'Make the deck',
            'capability': 'files',
            'execution_mode': 'auto',
            'acceptance': ['exports/deck.pptx exists'],
            HANDOFF: [LISTEN_STEP],
        }
        return spec, ''

    feature._specify = fixed_spec
    task = run_once(feature, feature.enqueue(str(brain), 'Deck', 'make the deck'))
    assert task['metadata'].get(HANDOFF) == [LISTEN_STEP]

    seen_prompts = []
    use_canned_model(feature, monkeypatch, 'Done: exports/deck.pptx', seen_prompts)
    asyncio.run(feature._execute(task))
    assert 'LEFT FOR THE OWNER' in seen_prompts[0] and LISTEN_STEP in seen_prompts[0]
    assert TasksFeature._card(task)['metadata'].get(HANDOFF) == [
        LISTEN_STEP
    ], 'the card gets the list'


# Checker ---------------------------------------------------------------------


def run_checker(tmp_path, monkeypatch, verdict):
    """Run the acceptance check with the model returning `verdict`.

    Returns ((passed, reason, method), prompts the model saw).
    """
    feature, brain = build_feature(tmp_path)
    seen_prompts = []
    use_canned_model(feature, monkeypatch, json.dumps(verdict), seen_prompts)
    task = {
        'id': 't1',
        'brain_root': str(brain),
        'intent': 'make the deck and upload it',
        'metadata': {'acceptance': ['deck exists', 'uploaded to Drive']},
    }
    worker_result = 'Deck at exports/deck.pptx. Upload: 67.8 MB is over the 10 MB cap.'
    outcome = asyncio.run(feature._check_acceptance(task, worker_result))
    return outcome, seen_prompts


def test_checker_passes_when_only_out_of_reach_steps_are_left(tmp_path, monkeypatch):
    explained = 'Upload exports/deck.pptx (67.8 MB) to Drive: over the 10 MB tool cap'
    verdict = {'pass': False, 'missing': 'not uploaded', 'owner_only': True, 'handoff': [explained]}
    (passed, reason, method), seen_prompts = run_checker(tmp_path, monkeypatch, verdict)
    assert (passed, method) == (True, 'ai')
    assert reason == explained
    assert 'owner_only' in seen_prompts[0] and 'WHAT THE WORKER COULD REACH' in seen_prompts[0]


def test_checker_still_fails_real_misses(tmp_path, monkeypatch):
    # A miss the worker could have fixed stays a failure, whatever handoff says.
    real_miss = {'pass': False, 'missing': 'deck missing', 'owner_only': False, 'handoff': ['x']}
    (passed, reason, method), _ = run_checker(tmp_path / 'a', monkeypatch, real_miss)
    assert (passed, reason, method) == (False, 'deck missing', 'ai')

    # owner_only without any handoff step explaining it is not enough either.
    unexplained = {'pass': False, 'missing': 'not uploaded', 'owner_only': True, 'handoff': []}
    (passed, reason, method), _ = run_checker(tmp_path / 'b', monkeypatch, unexplained)
    assert (passed, method) == (False, 'ai')

    (passed, reason, method), _ = run_checker(
        tmp_path / 'c', monkeypatch, {'pass': True, 'missing': 'nothing'}
    )
    assert (passed, reason, method) == (True, '', 'ai')


# End to end ------------------------------------------------------------------


def test_a_job_passed_with_handoff_is_done_and_rings_with_left_for_you(tmp_path):
    sent_reports = []
    feature, brain = build_feature(tmp_path, sent_reports)

    async def execute(task):
        result = 'Deck at exports/deck.pptx. Upload blocked: 67.8 MB is over the 10 MB cap.'
        return result, '', False, {}

    async def pass_with_handoff(task, result):
        return True, UPLOAD_TO_DRIVE, 'ai'

    feature._execute = execute
    feature._check_acceptance = pass_with_handoff
    task_id = feature.store.enqueue(
        feature._ensure(str(brain)),
        'Deck',
        'make the deck',
        capability='files',
        status='ready',
        metadata={'acceptance': ['deck exists'], HANDOFF: [LISTEN_STEP]},
    )

    task = run_once(feature, task_id)

    assert task['status'] == 'done', (task['status'], task.get('block_reason'))
    # The checker's step is appended after the ones the specifier set aside.
    assert task['metadata'][HANDOFF] == [LISTEN_STEP, UPLOAD_TO_DRIVE]
    ((report_args, report_kwargs),) = sent_reports
    assert UPLOAD_TO_DRIVE in report_args[1]
    assert (
        report_kwargs.get('quiet') is False
    ), 'a done job that leaves steps for the owner is not reported silently'


def test_recheck_stores_handoff(tmp_path):
    feature, brain = build_feature(tmp_path)
    store = feature.store
    task_id = store.enqueue(
        feature._ensure(str(brain)),
        'Deck',
        'make the deck',
        capability='files',
        status='ready',
        metadata={'acceptance': ['deck exists']},
    )
    store._db.execute("UPDATE tasks SET status='done' WHERE id=?", (task_id,))
    store._db.commit()
    task = store.set_acceptance(task_id, 'ai', 'x', handoff=['Upload the deck'])
    assert task['metadata'][HANDOFF] == ['Upload the deck'] and task['status'] == 'done'


if __name__ == '__main__':
    import pytest

    raise SystemExit(pytest.main([__file__, '-q']))
