"""Two Kanban job behaviours: the [SILENT] marker and done-criteria supplied with the job.

- 1483: reminders and webhooks already end quietly when the answer starts or
  finishes with [SILENT]. A Kanban job did not: it posted "[SILENT]" to the chat
  and the bell on every run, and the acceptance check might even reject it as
  an empty answer.
- 1481: when a script queued a job with exact wording, the specifier rewrote
  the intent and made up its own done-criteria on every run, so one and the
  same job could pass one day and land in acceptance_failed the next.

    python tests/python/test_kanban_silent_and_fixed_acceptance.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import sys

import pytest

from tasks import FIXED_ACCEPTANCE
from tasks import TasksDeps
from tasks import TasksFeature

TASK_PLUGIN_FILE = ROOT / 'system' / 'plugins' / 'naota-task' / 'plugin.py'


async def _empty_workflow_stream(*_args, **_kwargs):
    if False:
        yield {}


def build_feature(tmp_path, sent_reports):
    brain = tmp_path / 'brain'
    brain.mkdir(exist_ok=True)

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


def stub_worker(feature, answer, verdict, checked_results=None):
    """Replace the worker with a fixed answer and the checker with a fixed verdict."""

    async def execute(task):
        return answer, '', False, {}

    async def check(task, result):
        if checked_results is not None:
            checked_results.append(result)
        return verdict

    feature._execute = execute
    feature._check_acceptance = check


def queue_order_job(feature, brain, title):
    root = feature._ensure(str(brain))
    return feature.store.enqueue(
        root, title, 'Look for new orders', capability='files', status='ready'
    )


def run_once(feature, task_id):
    async def claim_and_wait():
        assert await feature._claim_and_spawn(task_id)
        await feature._workers[task_id]
        return feature.store.get_task(task_id)

    return asyncio.run(claim_and_wait())


def stub_specifier(feature, spec):
    async def specify(task):
        return spec, ''

    feature._specify = specify


# The [SILENT] marker --------------------------------------------------------

SILENT_ANSWERS = ['[SILENT]', 'Checked 12 orders, nothing new.\n[SILENT]', '**[SILENT]** no change']


@pytest.mark.parametrize('answer', SILENT_ANSWERS)
def test_silent_job_is_done_without_a_report_or_an_acceptance_check(tmp_path, answer):
    sent_reports = []
    checked_results = []
    feature, brain = build_feature(tmp_path, sent_reports)
    # The checker would reject the answer, so passing proves it was never asked.
    stub_worker(feature, answer, (False, 'empty answer', 'ai'), checked_results)

    task = run_once(feature, queue_order_job(feature, brain, 'Twice-daily check'))

    meta = task['metadata']
    assert task['status'] == 'done', (task['status'], task.get('block_reason'))
    assert meta.get('silent') is True and meta.get('acceptance_check') == 'silent'
    assert not checked_results, 'a [SILENT] answer must not go through the acceptance check'
    assert not sent_reports, 'a [SILENT] answer must not reach the chat or the bell'


def test_a_real_answer_still_reports(tmp_path):
    sent_reports = []
    feature, brain = build_feature(tmp_path, sent_reports)
    # The marker in the middle of a sentence is just text, not a request for silence.
    answer = 'Two new orders: #12 and #13. Mentioning [SILENT] in the middle does not count.'
    stub_worker(feature, answer, (True, '', 'ai'))

    task = run_once(feature, queue_order_job(feature, brain, 'Order check'))

    assert task['status'] == 'done' and not task['metadata'].get('silent')
    assert sent_reports, 'a real result is still sent'


# Done-criteria handed in with the job ---------------------------------------


def test_fixed_acceptance_survives_the_specifier(tmp_path):
    feature, brain = build_feature(tmp_path, [])
    exact_intent = "Export yesterday's orders to exports/orders.csv. Do not touch anything else."
    given_criteria = ['exports/orders.csv exists', 'The answer gives the number of orders']
    stub_specifier(
        feature,
        {
            'intent': 'REWRITTEN: also make a chart and email it',
            'capability': 'files',
            'execution_mode': 'auto',
            'acceptance': ['A chart PNG exists', 'An email was sent'],
        },
    )

    task_id = feature.enqueue(str(brain), 'Nightly export', exact_intent, acceptance=given_criteria)
    stored = feature.store.get_task(task_id)
    assert (
        stored['metadata'].get(FIXED_ACCEPTANCE) == given_criteria
    ), 'the criteria are stored with the job'

    task = run_once(feature, task_id)
    assert task['intent'] == exact_intent, 'the intent is kept word for word'
    assert (
        task['metadata'].get('acceptance') == given_criteria
    ), 'the check reads the handed-in criteria, not invented ones'
    assert task['capability'] == 'files', 'the specifier still picks the lane'


def test_without_fixed_acceptance_the_specifier_still_writes_them(tmp_path):
    feature, brain = build_feature(tmp_path, [])
    stub_specifier(
        feature,
        {
            'intent': 'Clear intent',
            'capability': 'files',
            'execution_mode': 'auto',
            'acceptance': ['Some file exists'],
        },
    )

    task = run_once(feature, feature.enqueue(str(brain), 'Loose job', 'do the thing'))
    assert task['intent'] == 'Clear intent' and (
        task['metadata'].get('acceptance') == ['Some file exists']
    )


# The naota_task chat tool ---------------------------------------------------


def load_task_plugin():
    spec = importlib.util.spec_from_file_location('naota_task_plugin_1481', TASK_PLUGIN_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_naota_task_passes_acceptance_through(tmp_path, monkeypatch):
    plugin = load_task_plugin()
    last_enqueue = {}

    class RecordingFeature:
        store = type('S', (), {'get_task': staticmethod(lambda tid: {})})()

        def enqueue(self, *args, **kwargs):
            last_enqueue['args'], last_enqueue['kwargs'] = args, kwargs
            return 't_1'

        def board_view(self, root):
            return {'orchestration': 'auto'}

        def workflow_directory_list(self, root):
            return []

    monkeypatch.setattr(plugin.tasks_mod, 'current', lambda: RecordingFeature())
    monkeypatch.setattr(plugin, '_workflows', lambda feature, root: {})
    ctx = type('C', (), {'vault_root': str(tmp_path)})()

    def add_job(title, **extra):
        return plugin._them({'title': title, 'intent': 'x', 'chat_id': 'web:1', **extra}, ctx)

    # Blank entries are dropped from a list of criteria.
    reply = add_job('Nightly export', acceptance=['exports/orders.csv exists', '  ', 'count given'])
    passed_on = last_enqueue['kwargs'].get('acceptance')
    assert passed_on == ['exports/orders.csv exists', 'count given'], last_enqueue
    assert 'Fixed done-criteria: 2' in reply

    add_job('Other', acceptance='a\nb\n')
    assert last_enqueue['kwargs'].get('acceptance') == [
        'a',
        'b',
    ], 'one criterion per line also works'

    add_job('Plain')
    assert 'acceptance' not in last_enqueue['kwargs'], 'no criteria, no change to the call'


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
