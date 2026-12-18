"""A background job is never left hanging without a word.

    python tests/run.py workflow_stop_asks_owner        (no network, no model call)

Some Kanban stops are the owner's to resolve: a workflow step still failing its check after the
last retry, a workflow waiting on an approval, or a run handed back to a person. Those must turn
the job into a question: blocked as `needs_input`, with a Q&A row on the Tasks page and in the
bell. The linear runner used to emit `step_error` and then `error` + `needs_input` with the same
text; the worker reacted to the step error first and either retried quietly (the verifier's reason
mentioned "timeout") or blocked the job without asking anything. The graph runner finished the
same stop as `done` with an empty result.

Both runners run for real on fake engines, and their event streams are fed through the real
Kanban worker.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import copy
import os
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-wf-stop-'))

import pytest  # noqa: E402

from tasks import TasksDeps, TasksFeature, workflow_stops_for_owner  # noqa: E402
import verify_rubric  # noqa: E402

# The rejection mentions "timeout" on purpose: the old worker mistook that step error for a
# network hiccup and retried straight away. FAIL, PASS, _drain and _workflow_brain are imported
# by test_verify_rubric.py, so their names and signatures stay put.
FAIL = '{"pass": false, "reason": "trang giá bị timeout nên bài thiếu giá", "fixes": "thêm giá"}'
PASS = '{"pass": true, "reason": "ok"}'

DEMO_WORKFLOW = (
    '---\ntype: workflow\nname: Demo\nslug: demo\nstatus: active\nsteps:\n'
    "  - agent: writer\n    task: 'Viết {{input}}'\n    verify_agent: checker\n    max_retries: 1\n"
    "  - agent: poster\n    task: 'Đăng {{prev}}'\n---\n"
)
DEMO_AGENTS = ('writer', 'checker', 'poster')
PUBLISH_PREFIX = 'Đăng'  # the second step's prompt; it must never start after a stop


def _drain(gen):
    async def collect():
        return [item async for item in gen]

    return asyncio.run(collect())


def _write_demo_brain(brain):
    (brain / 'workflows').mkdir(parents=True)
    (brain / 'agents').mkdir(parents=True)
    (brain / 'workflows' / 'demo.md').write_text(DEMO_WORKFLOW, encoding='utf-8')
    for slug in DEMO_AGENTS:
        (brain / 'agents' / f'{slug}.md').write_text(
            f'---\ntype: agent\nname: {slug}\nslug: {slug}\nrole: r\nskills: []\n---\nbody\n',
            encoding='utf-8',
        )


def _workflow_brain(tmp_path, monkeypatch, verify_answers, graph=False):
    """Set up a two-step workflow (step one is verified) on main.py's real runner, fake engines."""
    import config as cfgmod
    import main

    brain = tmp_path / 'brain'
    _write_demo_brain(brain)
    prompts_seen = []
    queued_verdicts = list(verify_answers)

    class ScriptedEngine:
        def __init__(self, **kwargs):
            self.model = None

        async def query(self, prompt):
            prompts_seen.append(prompt)
            if verify_rubric.STEP_RESULT_HEADING in prompt:  # this is the verifier speaking
                yield {
                    'type': 'final',
                    'content': queued_verdicts.pop(0) if queued_verdicts else '',
                }
                return
            yield {'type': 'final', 'content': f'draft {len(prompts_seen)}'}

    settings = copy.deepcopy(cfgmod._DEFAULT)
    if graph:
        settings['context_runtime']['mode'] = 'canary'
        settings['context_runtime']['workflow_canary'].update(
            {'allocation_basis_points': 10_000, 'allowed_slugs': ['demo']}
        )

    def ignore(*a, **k):
        return None

    main_overrides = {
        'claude_engine': lambda **k: ScriptedEngine(**k),
        '_brain_root': lambda b: str(brain),
        '_workflows_dir': lambda b: brain / 'workflows',
        '_agents_dir': lambda b: brain / 'agents',
        '_agent_memory': lambda b, s: '',
        '_log_agent_run': ignore,
    }
    for name, value in main_overrides.items():
        monkeypatch.setattr(main, name, value)
    monkeypatch.setattr(main.system_sync, 'ensure_synced', ignore)
    monkeypatch.setattr(main.system_sync, 'mirror_skills', ignore)
    monkeypatch.setattr(main.cfgmod, 'read_settings', lambda: settings)
    return main, prompts_seen


async def _report_ok(*_a, **_k):
    return True


def _write_file(path, text):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding='utf-8')


def _job_after_worker(tmp_path, events):
    """Push a workflow's events through the real Kanban worker; return the stored job afterwards."""

    async def replay(*_a, **_k):
        for event in events:
            yield event

    kanban_brain = tmp_path / 'kanban-brain'
    kanban_brain.mkdir(parents=True, exist_ok=True)
    deps = TasksDeps(
        brain_root=lambda v: str(kanban_brain),
        atomic_write_text=_write_file,
        execute_workflow=replay,
        workflows_dir=lambda b: Path(kanban_brain) / 'workflows',
        build_system_prompt=lambda b: 'system',
        aux_model=lambda: None,
        safe_tools=['Read', 'Write'],
        state_dir=tmp_path / 'kanban-state',
        scheduler_brains=lambda: [str(kanban_brain)],
        report=_report_ok,
    )
    feature = TasksFeature(deps)
    root = feature._ensure(str(kanban_brain))
    task_id = feature.store.enqueue(
        root, 'Bài S07', 'chạy quy trình', capability='files', status='ready', route='wf:demo'
    )
    claimed = feature.store.claim(task_id, 'w')
    assert claimed
    asyncio.run(feature._run_worker(claimed, 'w'))
    job = feature.store.get_task(task_id)
    feature.store.close()
    return job


def _expect_owner_question(job, *expected_phrases):
    assert job['status'] == 'blocked' and job['block_kind'] == 'needs_input', (
        job['status'],
        job['block_kind'],
        job['block_reason'],
    )
    qa_rows = (job.get('metadata') or {}).get('qa') or []
    assert qa_rows and not qa_rows[-1].get('a'), 'the owner gets a question to answer'
    for phrase in expected_phrases:
        assert phrase in qa_rows[-1]['q'], qa_rows[-1]['q']


def _run_gated(main):
    return _drain(
        main._execute_workflow_raw('brain', 'demo', input='S07', tools=['Read'], mode='auto')
    )


def _graph_runner_was_used(events):
    return any(e.get('node') for e in events if e['type'] == 'step_start')


def _publish_step_ran(prompts):
    return any(p.startswith(PUBLISH_PREFIX) for p in prompts)


# ---------------------------------------------------------------- linear runner


def test_linear_verify_failure_becomes_a_question(tmp_path, monkeypatch):
    main, prompts = _workflow_brain(tmp_path, monkeypatch, [FAIL, FAIL])
    events = _run_gated(main)
    kinds = [e['type'] for e in events]
    # What really happens: the step's own error row, then the stop for the owner, then nothing.
    assert kinds[-2:] == ['step_error', 'error'] and events[-1].get('needs_input'), kinds
    assert events[-2]['content'] == events[-1]['content']
    assert not _publish_step_ran(prompts), 'the next step does not run'
    _expect_owner_question(_job_after_worker(tmp_path, events), 'thiếu giá')


def test_linear_pass_still_finishes(tmp_path, monkeypatch):
    main, _ = _workflow_brain(tmp_path, monkeypatch, [PASS])
    events = _drain(main._execute_workflow_raw('brain', 'demo', input='S07'))
    assert events[-1]['type'] == 'done'


# ---------------------------------------------------------------- graph runner


def test_graph_verify_failure_ends_as_a_question_not_done(tmp_path, monkeypatch):
    main, prompts = _workflow_brain(tmp_path, monkeypatch, [FAIL, FAIL], graph=True)
    events = _run_gated(main)
    assert _graph_runner_was_used(events), 'the graph runner ran'
    assert 'done' not in [e['type'] for e in events], 'a run stopped on a failed check is not done'
    final = events[-1]
    assert (
        final['type'] == 'error' and final.get('needs_input') and 'thiếu giá' in final['content']
    ), final
    assert final.get('i') == 0 and final.get('agent') == 'writer', final
    assert not _publish_step_ran(prompts), 'the next step does not run'
    _expect_owner_question(_job_after_worker(tmp_path, events), 'thiếu giá')


def test_graph_pass_still_ends_done(tmp_path, monkeypatch):
    main, _ = _workflow_brain(tmp_path, monkeypatch, [PASS], graph=True)
    events = _drain(main._execute_workflow_raw('brain', 'demo', input='S07'))
    assert _graph_runner_was_used(events), 'the graph runner ran'
    assert events[-1]['type'] == 'done' and events[-1]['result'], events[-1]
    assert not [e for e in events if e['type'] == 'error']


def test_graph_engine_failure_is_not_turned_into_a_question():
    """Only a failed CHECK goes to the owner; a step that broke on a timeout ends as it always did."""
    import main
    from types import SimpleNamespace

    class CanaryState:
        def __init__(self, nodes):
            self.nodes = nodes

        def load_state(self, task_id):
            return {'nodes': self.nodes}

    def run_outcome(status, stop_reason):
        return SimpleNamespace(status=status, stop_reason=stop_reason, task_id='t1')

    graph = SimpleNamespace(node=lambda nid: None)
    failed_check = {'status': 'FAILED', 'verified': False, 'error': 'Bước 1 chưa qua kiểm chứng'}
    timed_out = {'status': 'FAILED', 'verified': None, 'error': 'node_timeout'}
    node_failed = run_outcome('FAILED', 'node_failed')

    def owner_stop(nodes, outcome):
        return main._graph_owner_stop(CanaryState(nodes), graph, outcome)

    assert owner_stop({'a': failed_check}, node_failed)['needs_input'] is True
    assert owner_stop({'a': failed_check, 'b': timed_out}, node_failed) is None
    assert owner_stop({'b': timed_out}, node_failed) is None
    assert owner_stop({'a': failed_check}, run_outcome('FAILED', 'checkpoint_failed')) is None
    assert owner_stop({'a': failed_check}, run_outcome('COMPLETED', 'objective_satisfied')) is None


# ---------------------------------------------------------------- every stop for the owner

OWNER_STOPS = [
    {'type': 'wait_user', 'node': 'w', 'prompt': 'Gửi email cho khách?'},
    {'type': 'escalation', 'reason': 'Agent gặp lại đúng một lỗi nhiều lần'},
    {'type': 'error', 'needs_input': True, 'content': "Quy trình 'Demo' đang tắt"},
]


@pytest.mark.parametrize('stop', OWNER_STOPS)
def test_a_step_error_before_a_stop_for_the_owner_does_not_win(tmp_path, stop):
    events = [
        {'type': 'start', 'workflow': 'Demo', 'steps': 2},
        {'type': 'step_start', 'i': 0, 'agent': 'writer'},
        {'type': 'step_error', 'i': 0, 'content': 'connection reset while fetching the price page'},
        stop,
    ]
    assert workflow_stops_for_owner(stop)
    _expect_owner_question(_job_after_worker(tmp_path, events))


def test_a_webhook_workflow_that_stops_for_the_owner_is_waiting_not_failed(monkeypatch):
    import main

    reason = 'Bước 1 chưa qua kiểm chứng: thiếu giá'

    async def stopped_for_owner(*_a, **_k):
        yield {'type': 'step_error', 'i': 0, 'content': reason}
        yield {'type': 'error', 'i': 0, 'needs_input': True, 'content': reason}

    monkeypatch.setattr(main, 'execute_workflow', stopped_for_owner)
    result, error, needs_input = asyncio.run(
        main._webhook_run_workflow('brain', 'demo', 'x', 'auto')
    )
    assert needs_input and not error and 'thiếu giá' in result


def test_an_engine_error_alone_is_still_an_error(tmp_path):
    events = [
        {'type': 'step_start', 'i': 0},
        {'type': 'step_error', 'i': 0, 'content': 'engine crashed'},
        {'type': 'error', 'i': 0, 'content': 'engine crashed'},
    ]
    assert not workflow_stops_for_owner(events[-1])
    job = _job_after_worker(tmp_path, events)
    assert job['block_kind'] != 'needs_input' and job['status'] in ('blocked', 'ready'), job[
        'status'
    ]


if __name__ == '__main__':
    import sys

    sys.exit(pytest.main([__file__, '-q']))
