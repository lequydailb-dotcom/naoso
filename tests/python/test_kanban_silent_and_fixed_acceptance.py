"""Two Kanban behaviours: the [SILENT] marker, and done-criteria that arrive together with the job.

- 1483: a reminder or webhook whose answer opens or closes with [SILENT] already ended without a
  word. A Kanban job did not: every run posted "[SILENT]" to the chat and the bell, and the
  acceptance check could even refuse it as an empty answer.
- 1481: a script that queued a job with precise wording saw the specifier reword the intent and
  invent fresh done-criteria on each run, so the very same job passed one day and ended in
  acceptance_failed the next.

Run on its own with: python tests/python/test_kanban_silent_and_fixed_acceptance.py
"""

from _paths import ROOT  # noqa: E402
import asyncio
import importlib.util
import sys
from types import SimpleNamespace

import pytest

from tasks import FIXED_ACCEPTANCE
from tasks import TasksDeps
from tasks import TasksFeature

TASK_PLUGIN_FILE = ROOT / 'system' / 'plugins' / 'naota-task' / 'plugin.py'


async def no_workflow_events(*_args, **_kwargs):
    for event in ():
        yield event


def build_feature(tmp_path, sent_reports):
    brain = tmp_path / 'brain'
    brain.mkdir(exist_ok=True)
    brain_dir = str(brain)

    async def keep_report(*args, **kwargs):
        sent_reports.append((args, kwargs))
        return True

    feature = TasksFeature(
        TasksDeps(
            brain_root=lambda _name: brain_dir,
            atomic_write_text=lambda _path, _text: None,
            execute_workflow=no_workflow_events,
            workflows_dir=lambda _name: brain / 'workflows',
            build_system_prompt=lambda _name: '',
            aux_model=lambda: None,
            safe_tools=['Read', 'Write', 'Edit', 'Glob', 'Grep', 'LS'],
            state_dir=tmp_path / 'state',
            report=keep_report,
        )
    )
    return feature, brain


def stub_worker(feature, answer, verdict, checked_results=None):
    """Give the worker a canned answer and the acceptance checker a canned verdict."""

    async def canned_answer(task):
        return answer, '', False, {}

    async def canned_verdict(task, result):
        if checked_results is not None:
            checked_results.append(result)
        return verdict

    feature._execute = canned_answer
    feature._check_acceptance = canned_verdict


def queue_order_job(feature, brain, title):
    return feature.store.enqueue(
        feature._ensure(str(brain)),
        title,
        'Look for new orders',
        capability='files',
        status='ready',
    )


def run_once(feature, task_id):
    async def claim_then_wait():
        assert await feature._claim_and_spawn(task_id)
        await feature._workers[task_id]
        return feature.store.get_task(task_id)

    return asyncio.run(claim_then_wait())


def stub_specifier(feature, spec):
    async def canned_spec(task):
        return spec, ''

    feature._specify = canned_spec


# Answers marked [SILENT] ------------------------------------------------------

SILENT_ANSWERS = ['[SILENT]', 'Checked 12 orders, nothing new.\n[SILENT]', '**[SILENT]** no change']


@pytest.mark.parametrize('answer', SILENT_ANSWERS)
def test_a_silent_answer_finishes_with_no_report_and_no_check(tmp_path, answer):
    sent_reports = []
    checked_results = []
    feature, brain = build_feature(tmp_path, sent_reports)
    # This checker would refuse the answer, so a Done result proves it was never consulted.
    stub_worker(feature, answer, (False, 'empty answer', 'ai'), checked_results)

    task = run_once(feature, queue_order_job(feature, brain, 'Twice-daily check'))

    metadata = task['metadata']
    assert task['status'] == 'done', (task['status'], task.get('block_reason'))
    assert metadata.get('silent') is True and metadata.get('acceptance_check') == 'silent'
    assert not checked_results, 'a [SILENT] answer must not go through the acceptance check'
    assert not sent_reports, 'a [SILENT] answer must not reach the chat or the bell'


def test_an_ordinary_answer_is_still_reported(tmp_path):
    sent_reports = []
    feature, brain = build_feature(tmp_path, sent_reports)
    # Written mid-sentence the marker is plain text; it does not ask for silence.
    answer = 'Two new orders: #12 and #13. Mentioning [SILENT] in the middle does not count.'
    stub_worker(feature, answer, (True, '', 'ai'))

    task = run_once(feature, queue_order_job(feature, brain, 'Order check'))

    assert task['status'] == 'done' and not task['metadata'].get('silent')
    assert sent_reports, 'a real result is still sent'


# Done-criteria handed in with the job -----------------------------------------

REWRITING_SPEC = {
    'intent': 'REWRITTEN: also make a chart and email it',
    'capability': 'files',
    'execution_mode': 'auto',
    'acceptance': ['A chart PNG exists', 'An email was sent'],
}
PLAIN_SPEC = {
    'intent': 'Clear intent',
    'capability': 'files',
    'execution_mode': 'auto',
    'acceptance': ['Some file exists'],
}


def test_criteria_given_with_the_job_outlive_the_specifier(tmp_path):
    feature, brain = build_feature(tmp_path, [])
    exact_intent = "Export yesterday's orders to exports/orders.csv. Do not touch anything else."
    given_criteria = ['exports/orders.csv exists', 'The answer gives the number of orders']
    stub_specifier(feature, REWRITING_SPEC)

    task_id = feature.enqueue(str(brain), 'Nightly export', exact_intent, acceptance=given_criteria)
    stored_metadata = feature.store.get_task(task_id)['metadata']
    assert (
        stored_metadata.get(FIXED_ACCEPTANCE) == given_criteria
    ), 'the criteria are stored with the job'

    task = run_once(feature, task_id)
    assert task['intent'] == exact_intent, 'the intent is kept word for word'
    checked_against = task['metadata'].get('acceptance')
    assert (
        checked_against == given_criteria
    ), 'the check reads the handed-in criteria, not invented ones'
    assert task['capability'] == 'files', 'the specifier still picks the lane'


def test_with_no_criteria_given_the_specifier_still_writes_some(tmp_path):
    feature, brain = build_feature(tmp_path, [])
    stub_specifier(feature, PLAIN_SPEC)

    task = run_once(feature, feature.enqueue(str(brain), 'Loose job', 'do the thing'))
    assert task['intent'] == 'Clear intent' and (
        task['metadata'].get('acceptance') == ['Some file exists']
    )


# Passing criteria through the naota_task chat tool ----------------------------


def load_task_plugin():
    spec = importlib.util.spec_from_file_location('naota_task_plugin_1481', TASK_PLUGIN_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RecordingFeature:
    """Just enough of TasksFeature for naota_task; remembers the last enqueue call."""

    store = SimpleNamespace(get_task=lambda task_id: {})

    def __init__(self):
        self.last_call = {}

    def enqueue(self, *args, **kwargs):
        self.last_call = {'args': args, 'kwargs': kwargs}
        return 't_1'

    def board_view(self, root):
        return {'orchestration': 'auto'}

    def workflow_directory_list(self, root):
        return []


def test_naota_task_hands_the_criteria_on(tmp_path, monkeypatch):
    plugin = load_task_plugin()
    recorder = RecordingFeature()
    monkeypatch.setattr(plugin.tasks_mod, 'current', lambda: recorder)
    monkeypatch.setattr(plugin, '_workflows', lambda feature, root: {})
    tool_context = SimpleNamespace(vault_root=str(tmp_path))

    def add_job(title, **extra):
        args = {'title': title, 'intent': 'x', 'chat_id': 'web:1', **extra}
        return plugin._them(args, tool_context)

    def criteria_passed():
        return recorder.last_call['kwargs'].get('acceptance')

    # Empty entries in a list of criteria are left out.
    reply = add_job('Nightly export', acceptance=['exports/orders.csv exists', '  ', 'count given'])
    assert criteria_passed() == ['exports/orders.csv exists', 'count given'], recorder.last_call
    assert 'Fixed done-criteria: 2' in reply

    add_job('Other', acceptance='a\nb\n')
    assert criteria_passed() == ['a', 'b'], 'one criterion per line also works'

    add_job('Plain')
    assert 'acceptance' not in recorder.last_call['kwargs'], 'no criteria, no change to the call'


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
