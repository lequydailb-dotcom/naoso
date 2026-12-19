"""Phase 10: workflows compiled into a capability graph, with checkpoints and resume.

Three invariants carry the phase: an old-format workflow behaves the same through the adapter, a
node that already finished is not re-run after a restart, and a write node never runs on its own.
"""

from _paths import SERVER  # noqa: E402,F401

import asyncio
import copy
import json
import re
from pathlib import Path

from cryptography.fernet import Fernet

import workflow_graph as wg
from context_runtime import ObserveRuntime
from workflow_runtime import WorkflowCanary, WorkflowPolicy

DASHBOARD = Path(__file__).resolve().parents[2] / 'dashboard'

LEGACY = {
    'name': 'Nghiên cứu rồi viết',
    'status': 'active',
    'steps': [
        {'agent': 'researcher', 'task': 'Tìm hiểu {{input}}'},
        {
            'agent': 'writer',
            'task': 'Viết bài từ: {{prev}}',
            'verify_agent': 'editor',
            'max_retries': 2,
        },
    ],
}

DEMO_WORKFLOW_MD = (
    '---\n'
    'type: workflow\nname: Demo\nslug: demo\nstatus: active\n'
    'steps:\n'
    "  - agent: researcher\n    task: 'Tìm {{input}}'\n"
    "  - agent: writer\n    task: 'Viết từ {{prev}}'\n"
    '---\n'
)


def cipher_pair():
    """(encrypt, decrypt) bound to one fresh Fernet key, so a reopened runtime can read state."""
    fernet = Fernet(Fernet.generate_key())

    def seal(text):
        return 'enc:' + fernet.encrypt(text.encode()).decode()

    def unseal(sealed):
        return fernet.decrypt(sealed[4:].encode()).decode()

    return seal, unseal


def workflow_settings(allocation=10_000, slugs=('demo',), allow_write=False, parallel=3):
    canary = {
        'policy_version': 'test-workflow-v1',
        'allocation_basis_points': allocation,
        'allowed_slugs': list(slugs),
        'max_parallel': parallel,
        'allow_write_nodes': allow_write,
        'max_nesting_depth': 1,
    }
    return {'context_runtime': {'mode': 'canary', 'workflow_canary': canary}}


def open_canary(folder, settings=None, graph_loader=None, ciphers=None):
    """A runtime plus a WorkflowCanary on `folder/rt`; pass the same `ciphers` to reopen it."""
    settings = settings or workflow_settings()
    seal, unseal = ciphers or cipher_pair()
    runtime = ObserveRuntime(folder / 'rt', settings_reader=lambda: settings)
    canary = WorkflowCanary(
        runtime, lambda: settings, graph_loader, state_encryptor=seal, state_decryptor=unseal
    )
    return runtime, canary


def recording_runner(log, outputs=None, fail_on=()):
    async def run(node, prompt):
        log.append({'node': node.id, 'agent': node.agent, 'prompt': prompt})
        if node.id in fail_on:
            return {'error': 'boom', 'output': ''}
        return {'output': (outputs or {}).get(node.id, f'out-{node.id}'), 'verified': True}

    return run


def model_step(node_id, agent, task, after=None):
    node = {'id': node_id, 'kind': 'model_step', 'agent': agent, 'task': task}
    if after:
        node['depends_on'] = list(after)
    return node


def mail_write_node(node_id='w', after=None, arguments=None):
    node = {'id': node_id, 'kind': 'capability', 'capability': 'mail_send', 'effect': 'write'}
    if after:
        node['depends_on'] = list(after)
    if arguments is not None:
        node['arguments'] = arguments
    return node


def native_graph(name, *nodes):
    return wg.compile_workflow({'name': name, 'nodes': list(nodes)}, 'demo')


def started(runtime, canary, graph, session, folder):
    trace = runtime.start_turn(session, str(folder), 'dashboard')
    canary.prepare(trace, graph, session)
    return trace


def wait_code(result):
    return next(event for event in result.events if event['type'] == 'wait_user')['code']


def resume_run(canary, runtime, task_id, graph, runner, **extra):
    pending = canary.resume(runtime.resume_trace(task_id), task_id, graph, runner, **extra)
    return asyncio.run(pending)


def node_ids(log):
    return [entry['node'] for entry in log]


# ---- legacy adapter ----


def test_old_format_keeps_its_shape_and_string_meaning():
    graph = wg.compile_workflow(LEGACY, 'demo')
    assert graph.adapter == wg.LEGACY_ADAPTER_VERSION
    assert [node.id for node in graph.nodes] == ['s0', 's1']
    first, second = graph.nodes
    # A straight chain: every step depends on the one before it.
    assert first.depends_on == () and second.depends_on == ('s0',)
    # The old format's verify fields survive the adapter.
    assert second.verify_agent == 'editor' and second.max_retries == 2
    # As with the old runner, the result is the last step only.
    assert graph.output_node_id == 's1'
    # The contracts are inferred, not read from the file.
    assert graph.input_contract['derived'] and graph.output_contract['derived']
    assert graph.max_risk == 'none' and graph.resumable


def test_revision_follows_content_and_is_stable():
    baseline = wg.compile_workflow(LEGACY, 'demo').revision
    assert wg.compile_workflow(LEGACY, 'demo').revision == baseline
    reworded = copy.deepcopy(LEGACY)
    reworded['steps'][0]['task'] = 'Tìm hiểu kỹ hơn {{input}}'
    assert wg.compile_workflow(reworded, 'demo').revision != baseline
    # A pure description change leaves the graph untouched.
    described = {**LEGACY, 'description': 'mô tả mới'}
    assert wg.compile_workflow(described, 'demo').revision == baseline


def test_placeholders_resolve_like_the_old_runner(tmp_path):
    runtime, canary = open_canary(tmp_path)
    graph = wg.compile_workflow(LEGACY, 'demo')
    trace = runtime.start_turn('sid-wf', str(tmp_path), 'dashboard')
    assert canary.prepare(trace, graph, 'sid-wf').action == 'execute'
    log = []
    result = asyncio.run(
        canary.run(trace, graph, 'thị trường cà phê', 'sid-wf', recording_runner(log))
    )
    assert result.status == 'COMPLETED'
    # {{input}} fills the first step and {{prev}} is the previous output, as before.
    assert log[0]['prompt'] == 'Tìm hiểu thị trường cà phê'
    assert log[1]['prompt'] == 'Viết bài từ: out-s0'
    assert result.output == 'out-s1'


# ---- DAG ----


def test_independent_nodes_share_a_layer(tmp_path):
    graph = native_graph(
        'song song',
        model_step('a', 'x', 'A'),
        model_step('b', 'y', 'B'),
        model_step('c', 'z', 'C', after=['a', 'b']),
    )
    assert graph.execution_layers() == (('a', 'b'), ('c',))

    runtime, canary = open_canary(tmp_path)
    trace = started(runtime, canary, graph, 'sid-par', tmp_path)
    concurrency = {'now': 0, 'peak': 0}

    async def overlapping(node, prompt):
        concurrency['now'] += 1
        concurrency['peak'] = max(concurrency['peak'], concurrency['now'])
        await asyncio.sleep(0.02)
        concurrency['now'] -= 1
        return {'output': f'out-{node.id}'}

    result = asyncio.run(canary.run(trace, graph, 'x', 'sid-par', overlapping))
    assert result.status == 'COMPLETED' and concurrency['peak'] == 2


def test_failed_parent_skips_children_unrun(tmp_path):
    graph = native_graph('chuỗi', model_step('a', 'x', 'A'), model_step('b', 'y', 'B', after=['a']))
    runtime, canary = open_canary(tmp_path)
    trace = started(runtime, canary, graph, 'sid-fail', tmp_path)
    log = []
    runner = recording_runner(log, fail_on=('a',))
    result = asyncio.run(canary.run(trace, graph, 'x', 'sid-fail', runner))
    assert result.status == 'FAILED'
    assert node_ids(log) == ['a'], 'a node whose parent failed must not run'


# ---- resume ----


def test_resume_leaves_finished_nodes_alone(tmp_path):
    graph = native_graph(
        'ba bước',
        model_step('a', 'x', 'A'),
        model_step('b', 'y', 'B', after=['a']),
        model_step('c', 'z', 'C', after=['b']),
    )
    settings = workflow_settings()
    ciphers = cipher_pair()
    runtime, canary = open_canary(tmp_path, settings, ciphers=ciphers)
    trace = started(runtime, canary, graph, 'sid-res', tmp_path)

    first_run = []

    async def dies_on_c(node, prompt):
        first_run.append(node.id)
        if node.id == 'c':
            raise RuntimeError('tiến trình chết')
        return {'output': f'out-{node.id}'}

    first = asyncio.run(canary.run(trace, graph, 'x', 'sid-res', dies_on_c))
    assert first.status == 'FAILED' and first_run == ['a', 'b', 'c']
    task_id = trace.task_id
    runtime.close()

    # A new process on the same database file.
    reopened, reopened_canary = open_canary(tmp_path, settings, ciphers=ciphers)
    second_run = []
    second = asyncio.run(
        reopened_canary.resume(
            reopened.resume_trace(task_id), task_id, graph, recording_runner(second_run)
        )
    )
    assert second.status == 'COMPLETED'
    assert node_ids(second_run) == ['c'], 'only the unfinished node may run again'
    assert set(second.reused_nodes) == {'a', 'b'}
    # Finished outputs come from the checkpoint rather than a second run.
    assert second_run[0]['prompt'] == 'C'


def test_resume_rejects_a_changed_definition(tmp_path):
    graph = wg.compile_workflow(LEGACY, 'demo')
    runtime, canary = open_canary(tmp_path)
    trace = started(runtime, canary, graph, 'sid-chg', tmp_path)
    asyncio.run(canary.run(trace, graph, 'x', 'sid-chg', recording_runner([], fail_on=('s1',))))
    task_id = trace.task_id

    rewritten = copy.deepcopy(LEGACY)
    rewritten['steps'][1]['task'] = 'Viết KHÁC HẲN từ {{prev}}'
    new_graph = wg.compile_workflow(rewritten, 'demo')
    log = []
    result = resume_run(canary, runtime, task_id, new_graph, recording_runner(log))
    assert result.status == 'FAILED'
    assert result.stop_reason == 'workflow_revision_mismatch'
    assert not log, 'once the definition changed no node may continue'


# ---- write nodes ----


def test_write_node_stops_and_waits(tmp_path):
    graph = native_graph('có ghi', model_step('a', 'x', 'soạn'), mail_write_node(after=['a']))
    assert graph.write_node_ids == ('w',) and graph.max_risk == 'write'

    # By default a workflow with a write node is turned away at admission.
    runtime, canary = open_canary(tmp_path)
    trace = runtime.start_turn('sid-w1', str(tmp_path), 'dashboard')
    assert canary.prepare(trace, graph, 'sid-w1').reason == 'write_nodes_not_enabled'

    # Even when enabled it runs only up to the write node and then STOPS to ask.
    runtime2, canary2 = open_canary(tmp_path / 'b', workflow_settings(allow_write=True))
    trace2 = runtime2.start_turn('sid-w2', str(tmp_path), 'dashboard')
    assert canary2.prepare(trace2, graph, 'sid-w2').action == 'execute'
    log = []
    result = asyncio.run(canary2.run(trace2, graph, 'x', 'sid-w2', recording_runner(log)))
    assert result.status == 'WAITING_USER'
    assert result.pending_node_id == 'w'
    assert result.stop_reason == 'write_node_needs_confirmation'
    assert node_ids(log) == ['a'], 'the write node must never be called'


def test_pending_wait_holds_until_the_matching_confirmation(tmp_path):
    graph = native_graph(
        'chờ',
        {'id': 'q', 'kind': 'wait_user', 'prompt': 'Duyệt nhé?'},
        model_step('b', 'y', 'tiếp', after=['q']),
    )
    runtime, canary = open_canary(tmp_path)
    trace = started(runtime, canary, graph, 'sid-wait', tmp_path)
    first = asyncio.run(canary.run(trace, graph, 'x', 'sid-wait', recording_runner([])))
    assert first.status == 'WAITING_USER' and first.pending_node_id == 'q'
    code = wait_code(first)
    assert code and len(code) == 6
    task_id = trace.task_id

    log = []

    def attempt(node_id, given_code):
        return resume_run(
            canary,
            runtime,
            task_id,
            graph,
            recording_runner(log),
            confirmed_node_id=node_id,
            confirmation_code=given_code,
        )

    # Wrong node: nothing moves.
    stuck = attempt('sai-node', code)
    assert stuck.status == 'WAITING_USER' and not log

    # Right node, WRONG code: still nothing, approval belongs to one exact intent.
    mismatched = attempt('q', 'XXXXXX')
    assert mismatched.status == 'WAITING_USER'
    assert mismatched.stop_reason == 'confirmation_code_mismatch'
    assert not log

    approved = attempt('q', code)
    assert approved.status == 'COMPLETED'
    assert node_ids(log) == ['b']


# ---- nested workflows ----


def test_nested_call_needs_a_pinned_revision(tmp_path):
    child_meta = {'name': 'con', 'steps': [{'agent': 'a', 'task': 'làm'}]}
    child = wg.compile_workflow(child_meta, 'con')
    call_node = {
        'id': 'n',
        'kind': 'workflow_call',
        'workflow': 'con',
        'workflow_revision': child.revision,
    }
    graph = native_graph('cha', call_node)
    assert graph.nested_slugs == ('con',)

    # The child was edited, so its revision no longer matches and the node fails instead of
    # quietly running the new version.
    edited_child = wg.compile_workflow(
        {**child_meta, 'steps': [{'agent': 'a', 'task': 'làm khác'}]}, 'con'
    )
    runtime, canary = open_canary(tmp_path, graph_loader=lambda slug: edited_child)
    trace = started(runtime, canary, graph, 'sid-n', tmp_path)
    result = asyncio.run(canary.run(trace, graph, 'x', 'sid-n', recording_runner([])))
    assert result.status == 'FAILED'


MALFORMED = {
    'nested_workflow_without_revision': [{'id': 'n', 'kind': 'workflow_call', 'workflow': 'con'}],
    'effect_not_allowed': [
        {'id': 'n', 'kind': 'capability', 'capability': 'rm', 'effect': 'dangerous'}
    ],
    'duplicate_node_id': [
        {'id': 'a', 'kind': 'model_step', 'agent': 'x'},
        {'id': 'a', 'kind': 'model_step', 'agent': 'y'},
    ],
    'unknown_or_forward_dependency': [
        {'id': 'a', 'kind': 'model_step', 'agent': 'x', 'depends_on': ['b']},
        {'id': 'b', 'kind': 'model_step', 'agent': 'y'},
    ],
    'unknown_node_kind': [{'id': 'a', 'kind': 'bịa ra'}],
    'model_step_without_agent': [{'id': 'a', 'kind': 'model_step', 'task': 'x'}],
    'capability_node_without_target': [{'id': 'a', 'kind': 'capability', 'effect': 'read'}],
    'compensation_for_unknown_node': [
        {'id': 'c', 'kind': 'compensation', 'compensates': 'không có'}
    ],
    'workflow_has_no_nodes': [],
    'invalid_node_id': [{'id': 'id có dấu cách', 'kind': 'model_step', 'agent': 'x'}],
}


def test_every_malformed_shape_is_rejected():
    """One case per rule, so removing any rule turns exactly that case red."""
    for expected, nodes in MALFORMED.items():
        try:
            wg.compile_workflow({'nodes': nodes}, 'demo')
        except wg.WorkflowContractError as exc:
            assert expected in str(exc), (expected, str(exc))
        else:
            raise AssertionError(f'phải từ chối: {expected}')

    # The workflow slug itself has to be valid.
    try:
        wg.compile_workflow(LEGACY, 'Slug Sai')
    except wg.WorkflowContractError as exc:
        assert 'invalid_workflow_slug' in str(exc)
    else:
        raise AssertionError('slug sai phải bị từ chối')

    # An old-format step without an agent cannot slip through the adapter either.
    try:
        wg.compile_workflow({'steps': [{'task': 'không có agent'}]}, 'demo')
    except wg.WorkflowContractError as exc:
        assert 'legacy_step_without_agent' in str(exc)
    else:
        raise AssertionError('bước cũ thiếu agent phải bị từ chối')


# ---- off by default ----


def repo_defaults():
    import config as cfgmod

    return copy.deepcopy(cfgmod._DEFAULT)


def defaults_with_canary(**workflow_overrides):
    settings = repo_defaults()
    settings['context_runtime']['mode'] = 'canary'
    overrides = {'allocation_basis_points': 10_000, 'allowed_slugs': ['demo'], **workflow_overrides}
    settings['context_runtime']['workflow_canary'].update(overrides)
    return settings


def test_repo_defaults_admit_no_workflow(tmp_path):
    settings = repo_defaults()
    policy = WorkflowPolicy.from_settings(settings)
    assert policy.allocation_basis_points == 0
    assert policy.allowed_slugs == ()
    assert policy.allow_write_nodes is False
    admitted, _bucket, reason = policy.admits('demo', 'bất kỳ session nào')
    assert not admitted and reason == 'mode_not_canary'

    runtime = ObserveRuntime(tmp_path / 'rt', settings_reader=lambda: settings)
    canary = WorkflowCanary(runtime, lambda: settings)
    trace = runtime.start_turn('sid-def', str(tmp_path), 'dashboard')
    graph = wg.compile_workflow(LEGACY, 'demo')
    assert canary.prepare(trace, graph, 'sid-def').action == 'legacy'


def test_write_node_runs_only_with_the_right_code(tmp_path):
    """The right code lets the write node RUN. A wrong code, wrong node or no approval never does."""
    graph = native_graph(
        'có ghi',
        model_step('a', 'x', 'soạn'),
        mail_write_node(after=['a'], arguments={'to': 'khach@vidu.com'}),
    )
    runtime, canary = open_canary(tmp_path, workflow_settings(allow_write=True))
    trace = started(runtime, canary, graph, 'sid-wc', tmp_path)

    performed = []

    async def capability_runner(node, approved):
        assert approved, 'only callable once approved'
        performed.append(node.id)
        return {'output': 'đã gửi'}

    first = asyncio.run(
        canary.run(
            trace, graph, 'x', 'sid-wc', recording_runner([]), capability_runner=capability_runner
        )
    )
    assert first.status == 'WAITING_USER' and first.pending_node_id == 'w'
    assert not performed, 'nothing may run before approval'
    code = wait_code(first)

    def attempt(given_code):
        return resume_run(
            canary,
            runtime,
            trace.task_id,
            graph,
            recording_runner([]),
            confirmed_node_id='w',
            confirmation_code=given_code,
            capability_runner=capability_runner,
        )

    # Wrong code: still nothing happens.
    rejected = attempt('XXXXXX')
    assert rejected.stop_reason == 'confirmation_code_mismatch' and not performed

    # Right code: it runs, exactly once.
    accepted = attempt(code)
    assert accepted.status == 'COMPLETED'
    assert performed == ['w']


def test_confirmation_code_is_derived_not_random(tmp_path):
    """The code comes from task + node + arguments, so a restart recomputes the same code and a
    code for one node is useless for another."""
    from workflow_runtime import _pending_code

    def single_write_node(recipient):
        graph = native_graph('x', mail_write_node(arguments={'to': recipient}))
        return graph.nodes[0]

    to_abc = single_write_node('a@b.c')
    to_other = single_write_node('KHAC@b.c')

    assert _pending_code('task-1', to_abc) == _pending_code('task-1', to_abc)
    assert _pending_code('task-1', to_abc) != _pending_code('task-2', to_abc)
    assert _pending_code('task-1', to_abc) != _pending_code(
        'task-1', to_other
    ), 'đổi tham số phải đổi mã, nếu không mã cũ duyệt được việc mới'


# ---- through main.execute_workflow ----


def stub_brain_hooks(monkeypatch, main, brain, settings):
    monkeypatch.setattr(main, '_brain_root', lambda b: str(brain))
    monkeypatch.setattr(main, '_workflows_dir', lambda b: brain / 'workflows')
    monkeypatch.setattr(main, '_agents_dir', lambda b: brain / 'agents')
    monkeypatch.setattr(main, '_agent_memory', lambda b, s: '')
    monkeypatch.setattr(main.system_sync, 'ensure_synced', lambda *a, **k: None)
    monkeypatch.setattr(main.system_sync, 'mirror_skills', lambda *a, **k: None)
    monkeypatch.setattr(main.cfgmod, 'read_settings', lambda: settings)


def demo_brain(tmp_path, monkeypatch, settings):
    """A real brain with the demo workflow and its two agents, wired for main.execute_workflow."""
    import main

    brain = tmp_path / 'brain'
    (brain / 'workflows').mkdir(parents=True)
    (brain / 'agents').mkdir(parents=True)
    (brain / 'workflows' / 'demo.md').write_text(DEMO_WORKFLOW_MD, encoding='utf-8')
    for slug in ('researcher', 'writer'):
        agent_md = f'---\ntype: agent\nname: {slug}\nslug: {slug}\nrole: r\nskills: []\n---\nthân\n'
        (brain / 'agents' / f'{slug}.md').write_text(agent_md, encoding='utf-8')

    prompts = []

    class CountingEngine:
        def __init__(self, *a, **k):
            self.model = None

        async def query(self, prompt):
            prompts.append(prompt)
            yield {'type': 'final', 'content': f'KQ({len(prompts)})'}

    monkeypatch.setattr(main, 'claude_engine', lambda **k: CountingEngine())
    monkeypatch.setattr(main, '_log_agent_run', lambda *a, **k: None)
    stub_brain_hooks(monkeypatch, main, brain, settings)
    return main, brain, prompts


def collect(stream):
    async def gather_all():
        return [event async for event in stream]

    return asyncio.run(gather_all())


def done_result(events):
    return next(event for event in events if event['type'] == 'done')['result']


def test_graph_and_legacy_paths_match(tmp_path, monkeypatch):
    """Spec invariant: today's workflows behave the SAME through the adapter."""
    # Old path: repo defaults (allocation 0).
    main, _brain, legacy_prompts = demo_brain(tmp_path / 'a', monkeypatch, repo_defaults())
    legacy_events = collect(main.execute_workflow('brain', 'demo', input='cà phê'))
    legacy_result = done_result(legacy_events)

    # New path: canary switched on for this slug only.
    main2, _brain2, graph_prompts = demo_brain(tmp_path / 'b', monkeypatch, defaults_with_canary())
    graph_events = collect(main2.execute_workflow('brain', 'demo', input='cà phê', session_id='s1'))
    graph_result = done_result(graph_events)

    # Same prompts to the agents, same final answer.
    assert legacy_prompts == graph_prompts == ['Tìm cà phê', 'Viết từ KQ(1)']
    assert legacy_result == graph_result == 'KQ(2)'
    # The new path still emits the events the dashboard listens for.
    assert {'start', 'step_start', 'step_done', 'done'} <= {event['type'] for event in graph_events}


def test_repo_defaults_stay_on_the_old_runner(tmp_path, monkeypatch):
    main, _brain, prompts = demo_brain(tmp_path, monkeypatch, repo_defaults())
    events = collect(main.execute_workflow('brain', 'demo', input='x', session_id='s'))
    assert [event['type'] for event in events][0] == 'start'
    # The graph path adds "node" to step_done; the old runner does not.
    assert all('node' not in event for event in events if event['type'] == 'step_done')
    assert prompts == ['Tìm x', 'Viết từ KQ(1)']


def test_graph_crash_falls_back_to_old_runner(tmp_path, monkeypatch):
    """A failure on the new path must not steal the user's run."""
    main, _brain, prompts = demo_brain(tmp_path, monkeypatch, defaults_with_canary())

    def broken_graph(*a, **k):
        raise RuntimeError('đường graph hỏng')

    monkeypatch.setattr(main, 'execute_workflow_graph', broken_graph)
    events = collect(main.execute_workflow('brain', 'demo', input='x', session_id='s'))
    assert done_result(events) == 'KQ(2)'
    assert prompts == ['Tìm x', 'Viết từ KQ(1)']


def test_manifest_omits_node_bodies(tmp_path, monkeypatch):
    main, _brain, _ = demo_brain(tmp_path, monkeypatch, repo_defaults())
    manifests = main.workflow_manifests('brain')
    assert len(manifests) == 1
    entry = manifests[0]
    assert entry['slug'] == 'demo' and entry['node_count'] == 2
    assert entry['max_risk'] == 'none' and entry['resumable'] is True
    assert entry['input_contract']['derived'] and entry['output_contract']['derived']
    # The node prompt text must not leak into the manifest.
    serialized = json.dumps(entry, ensure_ascii=False)
    assert 'Tìm {{input}}' not in serialized and 'Viết từ' not in serialized


def test_crash_after_events_does_not_run_twice(tmp_path, monkeypatch):
    """A failure midway must NOT trigger a second, full legacy run."""
    main, _brain, prompts = demo_brain(tmp_path, monkeypatch, defaults_with_canary())

    async def partial_then_crash(brain_, slug, input_='', tools=None, session_id='', mode=None):
        yield {'type': 'start', 'workflow': 'Demo', 'steps': 2}
        yield {'type': 'step_done', 'node': 's0', 'output': 'KQ(1)'}
        raise RuntimeError('đứt giữa chừng')

    monkeypatch.setattr(main, 'execute_workflow_graph', partial_then_crash)
    events = collect(main.execute_workflow('brain', 'demo', input='x', session_id='s'))
    assert not prompts, 'events already went out, so the old runner must not run again'
    assert events[-1]['type'] == 'error'


def test_each_brain_loads_its_own_nested_workflow(tmp_path, monkeypatch):
    """graph_loader closes over the brain identity; a shared canary would load the wrong brain.

    `_workflows_dir` here really honours its brain argument; otherwise the test would only be
    measuring its own monkeypatch and not the isolation between brains.
    """
    import main

    roots = {}
    for brain_name, task in (('brain-a', 'A {{input}}'), ('brain-b', 'B {{input}}')):
        root = tmp_path / brain_name
        (root / 'workflows').mkdir(parents=True)
        (root / 'workflows' / 'demo.md').write_text(
            f'---\ntype: workflow\nname: {brain_name}\nslug: demo\nstatus: active\n'
            f"steps:\n  - agent: researcher\n    task: '{task}'\n---\n",
            encoding='utf-8',
        )
        roots[brain_name] = root

    monkeypatch.setattr(main, '_workflows_dir', lambda b: roots[b] / 'workflows')

    graph_a = main._get_workflow_canary('brain-a').graph_loader('demo')
    graph_b = main._get_workflow_canary('brain-b').graph_loader('demo')
    assert graph_a is not None and graph_b is not None
    assert graph_a.name == 'brain-a' and graph_b.name == 'brain-b'
    assert graph_a.revision != graph_b.revision, 'every brain must get its own graph'


def test_graph_events_carry_the_step_index_for_studio(tmp_path, monkeypatch):
    """Studio uses `i` to know where to stream text. Without it the text is silently dropped."""
    main, _brain, _ = demo_brain(tmp_path, monkeypatch, defaults_with_canary())

    class ChattyEngine:
        def __init__(self, *a, **k):
            self.model = None

        async def query(self, prompt):
            yield {'type': 'text', 'content': 'từng'}
            yield {'type': 'tool_call', 'name': 'Read'}
            yield {'type': 'final', 'content': 'xong'}

    monkeypatch.setattr(main, 'claude_engine', lambda **k: ChattyEngine())
    events = collect(main.execute_workflow('brain', 'demo', input='x', session_id='s'))

    step_kinds = ('step_text', 'step_tool', 'step_start', 'step_done')
    step_events = [event for event in events if event['type'] in step_kinds]
    assert step_events, 'there must be step events'
    for event in step_events:
        assert 'i' in event, f"{event['type']} thiếu chỉ số bước"
        assert isinstance(event['i'], int)
    # And the index points at the right step instead of always being 0.
    assert {event['i'] for event in step_events if event['type'] == 'step_text'} == {0, 1}


def studio_source():
    return (DASHBOARD / 'studio.js').read_text(encoding='utf-8')


def studio_handler_block(source):
    """The body of runEventHandlers() in studio.js, which holds one handler per event type."""
    return source.split('function runEventHandlers(', 1)[1].split('function runWorkflow(', 1)[0]


def wait_notice_block(source):
    return source.split('function waitNoticeHtml(event) {', 1)[1].split('\n\t}', 1)[0]


GRAPH_EVENT_TYPES = {
    'start',
    'step_start',
    'step_text',
    'step_tool',
    'step_done',
    'step_error',
    'step_verify',
    'step_verify_result',
    'step_retry',
    'step_model',
    'resume',
    'replan',
    'wait_user',
    'escalation',
    'error',
    'done',
}


def test_studio_handles_every_graph_event_type():
    """An event the interface ignores is an event the user never sees.

    The server-side tests cannot catch this, because the server does emit every event.
    """
    handlers = studio_handler_block(studio_source())
    handled = set(re.findall(r'^\t\t\t([a-z_]+)\((?:event)?\) \{', handlers, re.M))
    # Everything execute_workflow_graph, workflow_runtime and agent_runtime emit.
    missing = GRAPH_EVENT_TYPES - handled
    assert not missing, f'Studio chưa xử lý: {sorted(missing)}'


def test_paused_workflow_does_not_look_like_a_crash():
    """Pausing for approval must close the stream AND say so, not go quiet like a crash."""
    source = studio_source()
    handlers = studio_handler_block(source)
    wait_handler = handlers.split('\t\t\twait_user(event) {', 1)[1].split('\t\t\t},', 1)[0]
    stop_body = handlers.split('const stop = () => {', 1)[1].split('};', 1)[0]
    assert (
        'stop();' in wait_handler and 'run.close();' in stop_body and 'card.finish();' in stop_body
    )
    assert 'close: () => stream.close()' in source
    assert 'waitNoticeHtml(event)' in wait_handler
    notice = wait_notice_block(source)
    # The wording moved into the i18n dictionary (and now says "bạn"), so the test follows the
    # meaning: the block must use the key, and the Vietnamese value must still say "waiting".
    assert "t('studio.wait1')" in notice
    vi_strings = (DASHBOARD / 'i18n' / 'vi.json').read_text(encoding='utf-8')
    assert 'chờ bạn duyệt' in vi_strings


def tasks_feature_running(tmp_path, workflow):
    from tasks import TasksDeps, TasksFeature

    deps = TasksDeps(
        brain_root=lambda b: str(tmp_path),
        atomic_write_text=lambda path, text: None,
        execute_workflow=workflow,
        workflows_dir=lambda b: tmp_path,
        build_system_prompt=lambda b: '',
        aux_model=lambda: None,
        safe_tools=[],
        state_dir=tmp_path,
    )
    return TasksFeature(deps)


def run_workflow_task(feature, tmp_path, intent):
    task = {'route': 'wf:demo', 'intent': intent, 'brain_root': str(tmp_path)}
    return asyncio.run(feature._execute(task))


def test_kanban_flags_a_paused_workflow_for_a_person(tmp_path):
    """A task whose workflow paused for approval must NOT be marked done with an empty result.

    This drives the real `_execute` with a fake execute_workflow instead of scanning source.
    """

    async def paused_workflow(brain_root, slug, intent, tools, source='other', mode=None):
        # tasks.py passes source="kanban" so the history records where a run came from; the
        # fake has to accept that keyword even though it ignores it.
        yield {'type': 'start', 'workflow': 'demo', 'steps': 2}
        yield {'type': 'step_done', 'i': 0, 'output': 'đã soạn xong'}
        yield {
            'type': 'wait_user',
            'node': 'w',
            'reason': 'write_node_needs_confirmation',
            'prompt': 'Gửi email cho khách?',
        }

    feature = tasks_feature_running(tmp_path, paused_workflow)
    result, error, needs_input, _meta = run_workflow_task(feature, tmp_path, 'gửi báo cáo')
    assert needs_input is True, 'it must move to the needs-a-person state'
    assert not error
    assert '[[NEEDS_INPUT]]' in result and 'chờ duyệt' in result
    assert 'Gửi email cho khách?' in result, 'it must say what is waiting for approval'


def test_kanban_surfaces_agent_escalation(tmp_path):
    async def escalating(brain_root, slug, intent, tools, source='other', mode=None):
        yield {'type': 'escalation', 'reason': 'repeated_failure_signature'}

    feature = tasks_feature_running(tmp_path, escalating)
    result, _error, needs_input, _meta = run_workflow_task(feature, tmp_path, 'x')
    assert needs_input is True and 'repeated_failure_signature' in result


def test_studio_approve_button_carries_the_code():
    """Same rule as the chat write path: the button label carries this node's code.

    A bare "Duyệt" button would approve whatever happens to be waiting.
    """
    source = studio_source()
    notice = wait_notice_block(source)
    assert 'wf-approve' in notice
    assert (
        "${escHtml(t('studio.approve'))} ${escHtml(event.code)}" in notice
    ), 'nhãn nút phải mang mã'
    assert "t('studio.wait_warn')" in notice, 'it must warn before the click'
    # The click sends all three identifiers instead of letting the server guess.
    assert source.count('wf-approve') == 2
    click_handler = source.split('wf-approve', 2)[2]
    for field in ('task_id', 'node', 'code'):
        assert field in click_handler, field


def test_resume_endpoint_rejects_an_unknown_task(tmp_path, monkeypatch):
    """A task that does not exist yields a clear error and runs nothing."""
    import main

    monkeypatch.setattr(
        main, 'load_workflow_graph', lambda b, s: wg.compile_workflow(LEGACY, 'demo')
    )
    events = collect(main.execute_workflow_resume('brain', 'demo', 'khong-co-task', 'w', 'ABC123'))
    assert events and events[0]['type'] == 'error'


WRITE_ONLY_WORKFLOW_MD = (
    '---\ntype: workflow\nname: Demo\nslug: demo\nstatus: active\n'
    'nodes:\n'
    '  - id: w\n    kind: capability\n    capability: mail_send\n'
    "    effect: write\n    arguments: {to: 'a@b.c'}\n---\n"
)


def test_main_capability_runner_blocks_unapproved_writes(tmp_path, monkeypatch):
    """The LAST fence in main.py: even if a layer above has a logic bug, no approval means no run.

    This is the real path (through mcp_hub), not the test's own fake runner.
    """
    import main

    settings = defaults_with_canary(allow_write_nodes=True)
    brain = tmp_path / 'brain'
    (brain / 'workflows').mkdir(parents=True)
    (brain / 'agents').mkdir(parents=True)
    (brain / 'workflows' / 'demo.md').write_text(WRITE_ONLY_WORKFLOW_MD, encoding='utf-8')

    mails = []

    async def mail_send(args):
        mails.append(args)
        return 'đã gửi'

    async def fake_discover(mode, vault_root=None, **kwargs):
        routes = {
            'mail_send': {
                'effect': 'write',
                'required_mode': 'safe',
                'health': 'healthy',
                'call': mail_send,
            }
        }
        return list(routes.keys()), routes

    stub_brain_hooks(monkeypatch, main, brain, settings)
    monkeypatch.setattr(main.mcp_hub, 'discover_all', fake_discover)

    events = collect(main.execute_workflow_graph('brain', 'demo', 'x', None, 'sid-w'))
    waits = [event for event in events if event['type'] == 'wait_user']
    assert waits, 'it must stop and ask before the write node'
    assert not mails, 'the write tool must never be called without approval'
    assert waits[0].get('code'), 'the pause must come with an approval code'


def test_second_layer_write_guard_works_on_its_own():
    """The second layer is never reached on the normal path, so it gets its own check."""
    import main

    node = native_graph('x', mail_write_node()).nodes[0]

    async def call(args):
        return 'ok'

    write_route = {'effect': 'write', 'call': call}
    read_route = {'effect': 'read', 'call': call}
    guard = main.workflow_capability_guard

    assert guard(node, write_route, False) == 'write_without_approval'
    assert guard(node, write_route, True) == ''
    assert guard(node, read_route, False) == ''
    assert guard(node, None, True) == 'capability_route_missing'
    assert guard(node, {'effect': 'write'}, True) == 'capability_route_missing'
    assert 'effect_not_allowed' in guard(node, {'effect': 'dangerous', 'call': call}, True)


if __name__ == '__main__':
    import sys
    import pytest

    sys.exit(pytest.main([__file__, '-q']))
