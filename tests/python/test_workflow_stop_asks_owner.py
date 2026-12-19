"""No background job is ever left stuck in silence.

    python tests/run.py workflow_stop_asks_owner        (offline, no model calls)

Some Kanban stops need the owner: a workflow step that still fails its check after the final
retry, a workflow paused for approval, or a run handed over to a person. Each of those has to turn
the job into a question, blocked as `needs_input`, with a Q&A row on the Tasks page and in the
bell. The linear runner used to send `step_error` followed by `error` + `needs_input` carrying the
same text. The worker acted on the step error first, and either retried silently (whenever the
verifier's reason contained "timeout") or blocked the job without asking anything. The graph
runner ended the very same stop as `done` with an empty result.

Here both runners really run, on fake engines, and what they emit goes through the real Kanban
worker.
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

# test_verify_rubric.py imports FAIL, PASS, _drain and _workflow_brain from here, so those four
# keep their names and signatures. The rejection says "timeout" deliberately: the old worker took
# that step error for a network blip and retried at once.
FAIL = '{"pass": false, "reason": "trang giá bị timeout nên bài thiếu giá", "fixes": "thêm giá"}'
PASS = '{"pass": true, "reason": "ok"}'

WORKFLOW_FILE = '\n'.join(
    (
        '---',
        'type: workflow',
        'name: Demo',
        'slug: demo',
        'status: active',
        'steps:',
        '  - agent: writer',
        "    task: 'Viết {{input}}'",
        '    verify_agent: checker',
        '    max_retries: 1',
        '  - agent: poster',
        "    task: 'Đăng {{prev}}'",
        '---',
        '',
    )
)
AGENT_SLUGS = ('writer', 'checker', 'poster')
SECOND_STEP_PROMPT_START = 'Đăng'  # how step two's prompt begins; it must not run after a stop


def _drain(gen):
    async def gather():
        return [event async for event in gen]

    return asyncio.run(gather())


def create_demo_brain(brain):
    workflows, agents = brain / 'workflows', brain / 'agents'
    workflows.mkdir(parents=True)
    agents.mkdir(parents=True)
    (workflows / 'demo.md').write_text(WORKFLOW_FILE, encoding='utf-8')
    for slug in AGENT_SLUGS:
        card = f'---\ntype: agent\nname: {slug}\nslug: {slug}\nrole: r\nskills: []\n---\nbody\n'
        (agents / f'{slug}.md').write_text(card, encoding='utf-8')


def _workflow_brain(tmp_path, monkeypatch, verify_answers, graph=False):
    """Two-step workflow (step one verified) on main.py's real runner, with scripted engines."""
    import config as cfgmod
    import main

    brain = tmp_path / 'brain'
    create_demo_brain(brain)
    prompts = []
    verdicts = list(verify_answers)

    class FakeEngine:
        def __init__(self, **options):
            self.model = None

        async def query(self, prompt):
            prompts.append(prompt)
            is_verifier = verify_rubric.STEP_RESULT_HEADING in prompt
            if is_verifier:
                yield {'type': 'final', 'content': verdicts.pop(0) if verdicts else ''}
                return
            yield {'type': 'final', 'content': f'draft {len(prompts)}'}

    settings = copy.deepcopy(cfgmod._DEFAULT)
    if graph:
        runtime = settings['context_runtime']
        runtime['mode'] = 'canary'
        runtime['workflow_canary'].update(
            {'allocation_basis_points': 10_000, 'allowed_slugs': ['demo']}
        )

    def do_nothing(*args, **kwargs):
        return None

    replacements = (
        (main, 'claude_engine', lambda **options: FakeEngine(**options)),
        (main, '_brain_root', lambda b: str(brain)),
        (main, '_workflows_dir', lambda b: brain / 'workflows'),
        (main, '_agents_dir', lambda b: brain / 'agents'),
        (main, '_agent_memory', lambda b, s: ''),
        (main, '_log_agent_run', do_nothing),
        (main.system_sync, 'ensure_synced', do_nothing),
        (main.system_sync, 'mirror_skills', do_nothing),
        (main.cfgmod, 'read_settings', lambda: settings),
    )
    for target, name, value in replacements:
        monkeypatch.setattr(target, name, value)
    return main, prompts


async def always_delivered(*args, **kwargs):
    return True


def save_text(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


def job_after_worker(tmp_path, events):
    """Feed a workflow's events to the real Kanban worker and return the job it stored."""

    async def emit_events(*args, **kwargs):
        for event in events:
            yield event

    brain = tmp_path / 'kanban-brain'
    brain.mkdir(parents=True, exist_ok=True)
    feature = TasksFeature(
        TasksDeps(
            brain_root=lambda v: str(brain),
            atomic_write_text=save_text,
            execute_workflow=emit_events,
            workflows_dir=lambda b: Path(brain) / 'workflows',
            build_system_prompt=lambda b: 'system',
            aux_model=lambda: None,
            safe_tools=['Read', 'Write'],
            state_dir=tmp_path / 'kanban-state',
            scheduler_brains=lambda: [str(brain)],
            report=always_delivered,
        )
    )
    root = feature._ensure(str(brain))
    task_id = feature.store.enqueue(
        root, 'Bài S07', 'chạy quy trình', capability='files', status='ready', route='wf:demo'
    )
    claimed = feature.store.claim(task_id, 'w')
    assert claimed
    asyncio.run(feature._run_worker(claimed, 'w'))
    job = feature.store.get_task(task_id)
    feature.store.close()
    return job


def assert_owner_is_asked(job, *phrases):
    assert job['status'] == 'blocked' and job['block_kind'] == 'needs_input', (
        job['status'],
        job['block_kind'],
        job['block_reason'],
    )
    questions = (job.get('metadata') or {}).get('qa') or []
    assert questions and not questions[-1].get('a'), 'the owner gets a question to answer'
    latest = questions[-1]['q']
    for phrase in phrases:
        assert phrase in latest, latest


def run_with_gate(main):
    stream = main._execute_workflow_raw('brain', 'demo', input='S07', tools=['Read'], mode='auto')
    return _drain(stream)


def run_plain(main):
    return _drain(main._execute_workflow_raw('brain', 'demo', input='S07'))


def used_graph_runner(events):
    return any(event.get('node') for event in events if event['type'] == 'step_start')


def second_step_started(prompts):
    return any(prompt.startswith(SECOND_STEP_PROMPT_START) for prompt in prompts)


# Linear runner.


def test_linear_failed_check_asks_the_owner(tmp_path, monkeypatch):
    main, prompts = _workflow_brain(tmp_path, monkeypatch, [FAIL, FAIL])
    events = run_with_gate(main)
    kinds = [event['type'] for event in events]
    # The real tail: the step's own error, then the stop for the owner, then nothing more.
    assert kinds[-2:] == ['step_error', 'error'] and events[-1].get('needs_input'), kinds
    assert events[-2]['content'] == events[-1]['content']
    assert not second_step_started(prompts), 'the next step does not run'
    assert_owner_is_asked(job_after_worker(tmp_path, events), 'thiếu giá')


def test_linear_passing_check_completes(tmp_path, monkeypatch):
    main, _prompts = _workflow_brain(tmp_path, monkeypatch, [PASS])
    assert run_plain(main)[-1]['type'] == 'done'


# Graph runner.


def test_graph_failed_check_asks_the_owner_instead_of_done(tmp_path, monkeypatch):
    main, prompts = _workflow_brain(tmp_path, monkeypatch, [FAIL, FAIL], graph=True)
    events = run_with_gate(main)
    assert used_graph_runner(events), 'the graph runner ran'
    assert 'done' not in [
        event['type'] for event in events
    ], 'a run stopped on a failed check is not done'
    last = events[-1]
    assert (
        last['type'] == 'error' and last.get('needs_input') and 'thiếu giá' in last['content']
    ), last
    assert last.get('i') == 0 and last.get('agent') == 'writer', last
    assert not second_step_started(prompts), 'the next step does not run'
    assert_owner_is_asked(job_after_worker(tmp_path, events), 'thiếu giá')


def test_graph_passing_check_completes(tmp_path, monkeypatch):
    main, _prompts = _workflow_brain(tmp_path, monkeypatch, [PASS], graph=True)
    events = run_plain(main)
    assert used_graph_runner(events), 'the graph runner ran'
    assert events[-1]['type'] == 'done' and events[-1]['result'], events[-1]
    assert not [event for event in events if event['type'] == 'error']


def test_graph_engine_breakage_is_not_a_question():
    """Only a failed CHECK reaches the owner; a step that broke on a timeout ends as before."""
    import main
    from types import SimpleNamespace

    class StoredRun:
        def __init__(self, nodes):
            self.nodes = nodes

        def load_state(self, task_id):
            return {'nodes': self.nodes}

    def outcome(status, stop_reason):
        return SimpleNamespace(status=status, stop_reason=stop_reason, task_id='t1')

    graph = SimpleNamespace(node=lambda node_id: None)
    check_failed = {'status': 'FAILED', 'verified': False, 'error': 'Bước 1 chưa qua kiểm chứng'}
    timed_out = {'status': 'FAILED', 'verified': None, 'error': 'node_timeout'}
    node_failed = outcome('FAILED', 'node_failed')

    def stop_for(nodes, result):
        return main._graph_owner_stop(StoredRun(nodes), graph, result)

    assert stop_for({'a': check_failed}, node_failed)['needs_input'] is True
    assert stop_for({'a': check_failed, 'b': timed_out}, node_failed) is None
    assert stop_for({'b': timed_out}, node_failed) is None
    assert stop_for({'a': check_failed}, outcome('FAILED', 'checkpoint_failed')) is None
    assert stop_for({'a': check_failed}, outcome('COMPLETED', 'objective_satisfied')) is None


# Every kind of stop that belongs to the owner.

STOPS_FOR_OWNER = [
    {'type': 'wait_user', 'node': 'w', 'prompt': 'Gửi email cho khách?'},
    {'type': 'escalation', 'reason': 'Agent gặp lại đúng một lỗi nhiều lần'},
    {'type': 'error', 'needs_input': True, 'content': "Quy trình 'Demo' đang tắt"},
]


@pytest.mark.parametrize('stop', STOPS_FOR_OWNER)
def test_earlier_step_error_does_not_override_owner_stop(tmp_path, stop):
    events = [
        {'type': 'start', 'workflow': 'Demo', 'steps': 2},
        {'type': 'step_start', 'i': 0, 'agent': 'writer'},
        {'type': 'step_error', 'i': 0, 'content': 'connection reset while fetching the price page'},
        stop,
    ]
    assert workflow_stops_for_owner(stop)
    assert_owner_is_asked(job_after_worker(tmp_path, events))


def test_webhook_workflow_stopped_for_owner_is_waiting(monkeypatch):
    import main

    reason = 'Bước 1 chưa qua kiểm chứng: thiếu giá'

    async def stop_for_owner(*args, **kwargs):
        yield {'type': 'step_error', 'i': 0, 'content': reason}
        yield {'type': 'error', 'i': 0, 'needs_input': True, 'content': reason}

    monkeypatch.setattr(main, 'execute_workflow', stop_for_owner)
    result, error, needs_input = asyncio.run(
        main._webhook_run_workflow('brain', 'demo', 'x', 'auto')
    )
    assert needs_input and not error and 'thiếu giá' in result


def test_plain_engine_error_stays_an_error(tmp_path):
    events = [
        {'type': 'step_start', 'i': 0},
        {'type': 'step_error', 'i': 0, 'content': 'engine crashed'},
        {'type': 'error', 'i': 0, 'content': 'engine crashed'},
    ]
    assert not workflow_stops_for_owner(events[-1])
    job = job_after_worker(tmp_path, events)
    assert job['block_kind'] != 'needs_input' and job['status'] in ('blocked', 'ready'), job[
        'status'
    ]


if __name__ == '__main__':
    import sys

    sys.exit(pytest.main([__file__, '-q']))
