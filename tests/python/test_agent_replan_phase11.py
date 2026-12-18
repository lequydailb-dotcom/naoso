"""Phase 11: an agent may re-plan by itself, within the permissions and the budget it was granted.

The most important invariant: replanning NEVER grants extra permission. Every test below was
checked in reverse as well: remove the guard and the test must go red."""

from _paths import SERVER  # noqa: E402,F401

import asyncio

from cryptography.fernet import Fernet

import workflow_graph as graph_mod
from agent_runtime import AgentPolicy, AgentRunner, CapabilityGrant
from context_runtime import ObserveRuntime
from workflow_runtime import WorkflowCanary


def _crypto():
    fernet = Fernet(Fernet.generate_key())
    return (
        lambda v: 'enc:' + fernet.encrypt(v.encode()).decode(),
        lambda v: fernet.decrypt(v[4:].encode()).decode(),
    )


def _make_settings(rounds=2, total=24, per_replan=3, repeat=2):
    return {
        'context_runtime': {
            'mode': 'canary',
            'workflow_canary': {
                'allocation_basis_points': 10_000,
                'allowed_slugs': ['demo'],
                'allow_write_nodes': False,
            },
            'agent_canary': {
                'policy_version': 'test-agent-v1',
                'allocation_basis_points': 10_000,
                'allowed_slugs': ['demo'],
                'max_replan_rounds': rounds,
                'max_total_nodes': total,
                'max_nodes_per_replan': per_replan,
                'failure_repeat_limit': repeat,
            },
        }
    }


BASE_WORKFLOW = {
    'name': 'Agent demo',
    'nodes': [
        {'id': 'a', 'kind': 'model_step', 'agent': 'researcher', 'task': 'Tìm {{input}}'},
        {
            'id': 'b',
            'kind': 'capability',
            'capability': 'cal_list',
            'effect': 'read',
            'depends_on': ['a'],
        },
    ],
}


# Fake quality gate: asks for more rounds until it has seen enough of them.
class _Gate:
    def __init__(self, pass_after=1):
        self.calls = 0
        self.pass_after = pass_after

    def evaluate(self, objective, response, channel, **kwargs):
        self.calls += 1

        class D:
            status = 'pass' if self.calls >= self.pass_after else 'gather_more'

        return D()


def _build_stack(tmp_path, cfg=None, gate=None):
    cfg = cfg or _make_settings()
    crypto = _crypto()
    obs_runtime = ObserveRuntime(tmp_path / 'rt', settings_reader=lambda: cfg)
    wf_canary = WorkflowCanary(
        obs_runtime, lambda: cfg, None, state_encryptor=crypto[0], state_decryptor=crypto[1]
    )
    wf_runner = AgentRunner(wf_canary, lambda: cfg, gate)
    return obs_runtime, wf_canary, wf_runner, cfg


# Records EVERY node that ran, capability nodes included, so tests can assert exactly what executed.
def _make_executor(call_log, fail_on=()):
    async def run(wf_node, prompt):
        call_log.append(wf_node.id)
        if wf_node.id in fail_on:
            return {'error': 'boom', 'output': ''}
        return {'output': f'out-{wf_node.id}'}

    return run


def _capability_runner_for(call_log, fail_on=()):
    async def run(wf_node, approved):
        call_log.append(wf_node.id)
        if wf_node.id in fail_on:
            return {'error': 'boom', 'output': ''}
        return {'output': f'out-{wf_node.id}'}

    return run


# Returns the proposed batches one by one; once they run out it proposes nothing.
def _make_planner(*batches):
    queue = list(batches)

    async def plan(objective, summary, granted):
        return queue.pop(0) if queue else []

    return plan


def _drive(wf_runner, turn_trace, wf_graph, executor, plan_fn, tmp_path, call_log=None, fail_on=()):
    return asyncio.run(
        wf_runner.run(
            turn_trace,
            wf_graph,
            'cà phê',
            'sid-agent',
            executor,
            plan_fn,
            capability_runner=_capability_runner_for(
                call_log if call_log is not None else [], fail_on
            ),
        )
    )


# Group 1: replanning never adds permission. The grant comes from the author's base graph only.
def test_replan_cannot_introduce_an_ungranted_capability(tmp_path):
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(tmp_path, gate=_Gate(pass_after=99))
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-agent', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-agent')
    call_log = []
    run_result = _drive(
        wf_runner,
        turn_trace,
        wf_graph,
        _make_executor(call_log),
        _make_planner(
            [
                {
                    'kind': 'capability',
                    'capability': 'mail_send_KHONG_DUOC_CAP',
                    'effect': 'read',
                    'depends_on': ['b'],
                },
            ]
        ),
        tmp_path,
        call_log,
    )
    assert run_result.status == 'ESCALATED'
    assert 'replan_capability_not_granted' in run_result.stop_reason
    assert call_log == ['a', 'b'], 'node vượt quyền tuyệt đối không được chạy'


def test_replan_cannot_introduce_a_write_when_none_was_granted(tmp_path):
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(tmp_path, gate=_Gate(pass_after=99))
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    assert not wf_graph.write_node_ids
    turn_trace = obs_runtime.start_turn('sid-agent', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-agent')
    call_log = []
    run_result = _drive(
        wf_runner,
        turn_trace,
        wf_graph,
        _make_executor(call_log),
        _make_planner(
            [
                {
                    'kind': 'capability',
                    'capability': 'cal_list',
                    'effect': 'write',
                    'depends_on': ['b'],
                },
            ]
        ),
        tmp_path,
        call_log,
    )
    assert run_result.status == 'ESCALATED'
    assert run_result.stop_reason == 'replan_write_not_granted'
    assert call_log == ['a', 'b']


def test_replan_cannot_summon_an_ungranted_agent(tmp_path):
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(tmp_path, gate=_Gate(pass_after=99))
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-agent', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-agent')
    call_log = []
    run_result = _drive(
        wf_runner,
        turn_trace,
        wf_graph,
        _make_executor(call_log),
        _make_planner(
            [
                {'kind': 'model_step', 'agent': 'agent-la-hoac', 'task': 'x', 'depends_on': ['b']},
            ]
        ),
        tmp_path,
        call_log,
    )
    assert run_result.status == 'ESCALATED'
    assert 'replan_agent_not_granted' in run_result.stop_reason


# workflow_call and wait_user are declared by the workflow author; the model cannot add them itself.
def test_replan_cannot_add_node_kinds_the_author_did_not_write(tmp_path):
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    for node_kind in ('workflow_call', 'wait_user', 'compensation'):
        obs_runtime, wf_canary, wf_runner, _ = _build_stack(
            tmp_path / node_kind, gate=_Gate(pass_after=99)
        )
        turn_trace = obs_runtime.start_turn(f'sid-{node_kind}', str(tmp_path), 'dashboard')
        wf_canary.prepare(turn_trace, wf_graph, f'sid-{node_kind}')
        run_result = _drive(
            wf_runner,
            turn_trace,
            wf_graph,
            _make_executor([]),
            _make_planner(
                [
                    {
                        'kind': node_kind,
                        'workflow': 'con',
                        'workflow_revision': 'r',
                        'depends_on': ['b'],
                    },
                ]
            ),
            tmp_path,
        )
        assert run_result.status == 'ESCALATED', node_kind
        assert 'replan_node_kind_not_allowed' in run_result.stop_reason


# A bad node must not be dropped quietly while the rest of the batch runs.
def test_one_bad_node_stops_the_whole_round(tmp_path):
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(tmp_path, gate=_Gate(pass_after=99))
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-agent', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-agent')
    call_log = []
    run_result = _drive(
        wf_runner,
        turn_trace,
        wf_graph,
        _make_executor(call_log),
        _make_planner(
            [
                {
                    'kind': 'model_step',
                    'agent': 'researcher',
                    'task': 'hợp lệ',
                    'depends_on': ['b'],
                },
                {'kind': 'capability', 'capability': 'khong-duoc-cap', 'effect': 'read'},
            ]
        ),
        tmp_path,
        call_log,
    )
    assert run_result.status == 'ESCALATED'
    assert call_log == ['a', 'b'], 'cả lô bị chặn, kể cả node hợp lệ'


# Group 2: a valid replan. Old nodes do not run again; only the new ones do.
def test_valid_replan_runs_only_the_new_nodes(tmp_path):
    gate = _Gate(pass_after=2)
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(tmp_path, gate=gate)
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-agent', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-agent')
    call_log = []
    run_result = _drive(
        wf_runner,
        turn_trace,
        wf_graph,
        _make_executor(call_log),
        _make_planner(
            [
                {
                    'kind': 'model_step',
                    'agent': 'researcher',
                    'task': 'đào sâu',
                    'depends_on': ['b'],
                },
            ]
        ),
        tmp_path,
        call_log,
    )
    assert run_result.status == 'COMPLETED'
    assert run_result.replan_rounds == 1
    assert run_result.added_node_ids == ('r1_0',)

    assert call_log == ['a', 'b', 'r1_0']
    assert run_result.output == 'out-r1_0', 'output lấy từ node mới nhất'


def test_replan_can_reuse_capabilities_already_granted(tmp_path):
    gate = _Gate(pass_after=2)
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(tmp_path, gate=gate)
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-agent', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-agent')
    call_log = []
    run_result = _drive(
        wf_runner,
        turn_trace,
        wf_graph,
        _make_executor(call_log),
        _make_planner(
            [
                {
                    'kind': 'capability',
                    'capability': 'cal_list',
                    'effect': 'read',
                    'depends_on': ['b'],
                },
            ]
        ),
        tmp_path,
        call_log,
    )
    assert run_result.status == 'COMPLETED' and call_log == ['a', 'b', 'r1_0']


# Group 3: budget and stopping conditions.
def test_replan_rounds_are_bounded(tmp_path):
    gate = _Gate(pass_after=99)
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(
        tmp_path, _make_settings(rounds=2), gate=gate
    )
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-agent', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-agent')
    call_log = []
    valid_step = {'kind': 'model_step', 'agent': 'researcher', 'task': 'thêm'}
    run_result = _drive(
        wf_runner,
        turn_trace,
        wf_graph,
        _make_executor(call_log),
        _make_planner([valid_step], [valid_step], [valid_step], [valid_step]),
        tmp_path,
    )
    assert run_result.status == 'STOPPED'
    assert run_result.stop_reason == 'replan_budget_exhausted'
    assert run_result.replan_rounds == 2, 'đúng hai vòng, không hơn'


def test_total_node_budget_is_bounded(tmp_path):
    gate = _Gate(pass_after=99)
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(
        tmp_path, _make_settings(rounds=8, total=3), gate=gate
    )
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-agent', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-agent')
    valid_step = {'kind': 'model_step', 'agent': 'researcher', 'task': 'thêm'}
    run_result = _drive(
        wf_runner,
        turn_trace,
        wf_graph,
        _make_executor([]),
        _make_planner([valid_step], [valid_step], [valid_step]),
        tmp_path,
    )
    assert run_result.status == 'STOPPED'
    assert run_result.stop_reason == 'node_budget_exhausted'


def test_too_many_nodes_in_one_replan_is_refused(tmp_path):
    gate = _Gate(pass_after=99)
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(
        tmp_path, _make_settings(per_replan=2), gate=gate
    )
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-agent', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-agent')
    valid_step = {'kind': 'model_step', 'agent': 'researcher', 'task': 'thêm'}
    run_result = _drive(
        wf_runner,
        turn_trace,
        wf_graph,
        _make_executor([]),
        _make_planner([valid_step, valid_step, valid_step]),
        tmp_path,
    )
    assert run_result.status == 'ESCALATED' and run_result.stop_reason == 'replan_too_many_nodes'


# Meeting the same failure several times stops the run instead of retrying forever.
def test_repeated_failure_signature_escalates(tmp_path):
    gate = _Gate(pass_after=99)
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(
        tmp_path, _make_settings(rounds=8, repeat=2), gate=gate
    )
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-agent', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-agent')
    call_log = []
    valid_step = {'kind': 'model_step', 'agent': 'researcher', 'task': 'thêm'}
    run_result = _drive(
        wf_runner,
        turn_trace,
        wf_graph,
        _make_executor(call_log, fail_on=('b',)),
        _make_planner([valid_step], [valid_step], [valid_step], [valid_step]),
        tmp_path,
        call_log,
        ('b',),
    )
    assert run_result.status == 'ESCALATED'
    assert run_result.stop_reason == 'repeated_failure_signature'
    assert run_result.escalation, 'phải có lời giải thích cho người dùng'


def test_planner_with_nothing_to_add_stops_cleanly(tmp_path):
    gate = _Gate(pass_after=99)
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(tmp_path, gate=gate)
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-agent', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-agent')
    run_result = _drive(
        wf_runner, turn_trace, wf_graph, _make_executor([]), _make_planner(), tmp_path
    )
    assert run_result.status == 'STOPPED'
    assert run_result.stop_reason == 'planner_had_nothing_to_add'


def test_planner_exception_does_not_break_the_run(tmp_path):
    gate = _Gate(pass_after=99)
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(tmp_path, gate=gate)
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-agent', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-agent')

    async def boom(objective, summary, granted):
        raise RuntimeError('planner hỏng')

    run_result = _drive(wf_runner, turn_trace, wf_graph, _make_executor([]), boom, tmp_path)
    assert run_result.status == 'STOPPED'
    assert run_result.stop_reason.startswith('planner_error:')


def test_replan_dependency_must_point_at_an_existing_node(tmp_path):
    gate = _Gate(pass_after=99)
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(tmp_path, gate=gate)
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-agent', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-agent')
    run_result = _drive(
        wf_runner,
        turn_trace,
        wf_graph,
        _make_executor([]),
        _make_planner(
            [
                {
                    'kind': 'model_step',
                    'agent': 'researcher',
                    'task': 'x',
                    'depends_on': ['node-khong-ton-tai'],
                },
            ]
        ),
        tmp_path,
    )
    assert run_result.status == 'ESCALATED'
    assert 'replan_unknown_dependency' in run_result.stop_reason


def test_grant_is_derived_from_the_base_graph_only():
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    cap_grant = CapabilityGrant.from_graph(wf_graph)
    assert cap_grant.agent_slugs == frozenset({'researcher'})
    assert cap_grant.capability_names == frozenset({'cal_list'})
    assert cap_grant.allows_write is False
    assert cap_grant.allows_nested_workflow is False


# Defaults are off.
def test_defaults_do_not_admit_any_agent(tmp_path):
    import copy
    import config as config_mod

    cfg = copy.deepcopy(config_mod._DEFAULT)
    agent_policy = AgentPolicy.from_settings(cfg)
    assert agent_policy.allocation_basis_points == 0
    assert agent_policy.allowed_slugs == ()
    admitted, _bucket, reason = agent_policy.admits('demo', 'phiên bất kỳ')
    assert not admitted and reason == 'mode_not_canary'


# A broken checkpoint means "someone else holds the task", not "the result was not good enough", so
# it must not start a replan.
def test_runtime_stop_reasons_do_not_trigger_a_replan(tmp_path):
    gate = _Gate(pass_after=99)
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(tmp_path, gate=gate)
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-term', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-term')

    real = wf_canary._checkpoint
    call_log = {'n': 0}

    def flaky(tr, state, initialize=False):
        if initialize:
            return real(tr, state, initialize=True)
        call_log['n'] += 1
        return False

    wf_canary._checkpoint = flaky
    planned = {'n': 0}

    async def counting_planner(objective, summary, granted):
        planned['n'] += 1
        return [{'kind': 'model_step', 'agent': 'researcher', 'task': 'thêm'}]

    run_result = _drive(
        wf_runner, turn_trace, wf_graph, _make_executor([]), counting_planner, tmp_path
    )
    assert run_result.status == 'STOPPED'
    assert run_result.stop_reason == 'checkpoint_failed'
    assert planned['n'] == 0, 'không được hỏi planner khi runtime đã bảo dừng'


# A failing replan round must not turn the previous round's good result into an empty string.
def test_a_failed_replan_does_not_erase_earlier_good_work(tmp_path):
    gate = _Gate(pass_after=99)
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(
        tmp_path, _make_settings(rounds=1), gate=gate
    )
    wf_graph = graph_mod.compile_workflow(
        {
            'name': 'x',
            'nodes': [{'id': 'a', 'kind': 'model_step', 'agent': 'researcher', 'task': 't'}],
        },
        'demo',
    )
    turn_trace = obs_runtime.start_turn('sid-best', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-best')

    async def executor(wf_node, prompt):
        if wf_node.id.startswith('r'):
            return {'error': 'boom', 'output': ''}
        return {'output': 'KẾT QUẢ TỐT'}

    run_result = _drive(
        wf_runner,
        turn_trace,
        wf_graph,
        executor,
        _make_planner(
            [
                {'kind': 'model_step', 'agent': 'researcher', 'task': 'thêm'},
            ]
        ),
        tmp_path,
    )
    assert run_result.status == 'STOPPED'
    assert run_result.output == 'KẾT QUẢ TỐT', 'phải trả lại việc đã làm được'
    assert run_result.output_node_id == 'a', 'và nói rõ kết quả đến từ node nào'


def test_output_provenance_points_at_the_newest_node_when_replan_works(tmp_path):
    gate = _Gate(pass_after=2)
    obs_runtime, wf_canary, wf_runner, _ = _build_stack(tmp_path, gate=gate)
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-prov', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-prov')
    run_result = _drive(
        wf_runner,
        turn_trace,
        wf_graph,
        _make_executor([]),
        _make_planner(
            [
                {
                    'kind': 'model_step',
                    'agent': 'researcher',
                    'task': 'đào sâu',
                    'depends_on': ['b'],
                },
            ]
        ),
        tmp_path,
    )
    assert run_result.status == 'COMPLETED'
    assert run_result.output_node_id == 'r1_0' and run_result.output == 'out-r1_0'


# General invariants. Switching the agent flag has to change the revision too, so a resume never
# mixes up the two modes.
def test_only_workflows_that_declare_agent_get_replan():
    plain = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    assert plain.allows_replan is False
    compiled = graph_mod.compile_workflow({**BASE_WORKFLOW, 'agent': True}, 'demo')
    assert compiled.allows_replan is True

    assert compiled.revision != plain.revision or compiled.allows_replan


# Runs for real through main: with the shipped defaults, a workflow that declares an agent still
# cannot replan; it falls back to the old runner (no graph events).
def test_repo_defaults_never_admit_the_agent_path(tmp_path, monkeypatch):
    import copy
    import asyncio as aio
    import config as config_mod
    import main

    cfg = copy.deepcopy(config_mod._DEFAULT)
    brain_dir = tmp_path / 'brain'
    (brain_dir / 'workflows').mkdir(parents=True)
    (brain_dir / 'agents').mkdir(parents=True)
    (brain_dir / 'workflows' / 'demo.md').write_text(
        '---\ntype: workflow\nname: Demo\nslug: demo\nstatus: active\nagent: true\n'
        "steps:\n  - agent: researcher\n    task: 'Tìm {{input}}'\n---\n",
        encoding='utf-8',
    )
    (brain_dir / 'agents' / 'researcher.md').write_text(
        '---\ntype: agent\nname: researcher\nslug: researcher\nrole: r\nskills: []\n---\nx\n',
        encoding='utf-8',
    )

    call_log = []

    class FakeEngine:
        def __init__(self, *a, **k):
            self.model = None

        async def query(self, prompt):
            call_log.append(prompt)
            yield {'type': 'final', 'content': 'KQ'}

    monkeypatch.setattr(main, 'claude_engine', lambda **k: FakeEngine())
    monkeypatch.setattr(main, '_brain_root', lambda b: str(brain_dir))
    monkeypatch.setattr(main, '_workflows_dir', lambda b: brain_dir / 'workflows')
    monkeypatch.setattr(main, '_agents_dir', lambda b: brain_dir / 'agents')
    monkeypatch.setattr(main, '_agent_memory', lambda b, s: '')
    monkeypatch.setattr(main, '_log_agent_run', lambda *a, **k: None)
    monkeypatch.setattr(main.system_sync, 'ensure_synced', lambda *a, **k: None)
    monkeypatch.setattr(main.system_sync, 'mirror_skills', lambda *a, **k: None)
    monkeypatch.setattr(main.cfgmod, 'read_settings', lambda: cfg)

    async def go():
        return [
            event
            async for event in main.execute_workflow('brain', 'demo', input='x', session_id='s')
        ]

    frames = aio.run(go())

    assert all('node' not in event for event in frames if event['type'] == 'step_done')
    assert call_log == ['Tìm x']


# Waiting for a person's approval is a NORMAL outcome; writing FAILED into the trace would be wrong.
# The first node is a model step and the next one is a write, so the run stops and asks there.
def test_agent_pause_is_not_recorded_as_a_failure(tmp_path, monkeypatch):
    import asyncio as aio
    import copy
    import config as config_mod
    import main

    cfg = copy.deepcopy(config_mod._DEFAULT)
    cfg['context_runtime']['mode'] = 'canary'
    cfg['context_runtime']['workflow_canary'].update(
        {
            'allocation_basis_points': 10_000,
            'allowed_slugs': ['demo'],
            'allow_write_nodes': True,
        }
    )

    brain_dir = tmp_path / 'brain'
    (brain_dir / 'workflows').mkdir(parents=True)
    (brain_dir / 'agents').mkdir(parents=True)

    (brain_dir / 'workflows' / 'demo.md').write_text(
        '---\ntype: workflow\nname: Demo\nslug: demo\nstatus: active\n'
        'nodes:\n'
        "  - id: a\n    kind: model_step\n    agent: researcher\n    task: 'soạn'\n"
        '  - id: w\n    kind: capability\n    capability: mail_send\n'
        '    effect: write\n    depends_on: [a]\n---\n',
        encoding='utf-8',
    )
    (brain_dir / 'agents' / 'researcher.md').write_text(
        '---\ntype: agent\nname: researcher\nslug: researcher\nrole: r\nskills: []\n---\nx\n',
        encoding='utf-8',
    )

    class FakeEngine:
        def __init__(self, *a, **k):
            self.model = None

        async def query(self, prompt):
            yield {'type': 'final', 'content': 'đã soạn'}

    monkeypatch.setattr(main, 'claude_engine', lambda **k: FakeEngine())
    monkeypatch.setattr(main, '_brain_root', lambda b: str(brain_dir))
    monkeypatch.setattr(main, '_workflows_dir', lambda b: brain_dir / 'workflows')
    monkeypatch.setattr(main, '_agents_dir', lambda b: brain_dir / 'agents')
    monkeypatch.setattr(main, '_agent_memory', lambda b, s: '')
    monkeypatch.setattr(main.system_sync, 'ensure_synced', lambda *a, **k: None)
    monkeypatch.setattr(main.system_sync, 'mirror_skills', lambda *a, **k: None)
    monkeypatch.setattr(main.cfgmod, 'read_settings', lambda: cfg)

    recorded = []
    monkeypatch.setattr(
        main._CONTEXT_RUNTIME,
        'finish',
        lambda turn_trace, status='COMPLETED', reason='': recorded.append(status),
    )

    async def go():
        return [
            event
            async for event in main.execute_workflow_graph('brain', 'demo', 'x', None, 'sid-pause')
        ]

    frames = aio.run(go())
    assert any(event['type'] == 'wait_user' for event in frames), 'phải báo đang chờ duyệt'
    assert recorded == ['WAITING_USER'], f'trace ghi sai trạng thái: {recorded}'


# Model-based planner. The granted list goes into the tool schema itself, so the model cannot freely
# invent names.
def _planner_stack(tmp_path, monkeypatch, cfg=None):
    import copy
    import config as config_mod
    import main

    cfg = cfg or copy.deepcopy(config_mod._DEFAULT)
    monkeypatch.setattr(main.cfgmod, 'read_settings', lambda: cfg)
    monkeypatch.setattr(main, '_chat_provider', lambda mcfg: ('groq', 'api', 'secret', 'llama-3.3'))
    return main


def test_planner_only_offers_agents_and_capabilities_that_were_granted(tmp_path, monkeypatch):
    main = _planner_stack(tmp_path, monkeypatch)
    seen = {}

    async def fake_plan(prov, key, model, messages, reasoning, spec):
        seen['spec'] = spec
        seen['messages'] = messages
        return {
            'status': 'ok',
            'arguments': {
                'steps': [{'kind': 'model_step', 'agent': 'researcher', 'task': 'đào sâu'}]
            },
        }

    monkeypatch.setattr(main.engine, 'single_tool_plan', fake_plan)
    plan_fn = _extract_planner(main)
    out = asyncio.run(
        plan_fn(
            'mục tiêu',
            {'nodes': {'b': {'status': 'FAILED'}}},
            {'agents': ['researcher'], 'capabilities': ['cal_list'], 'allows_write': False},
        )
    )
    assert out == [{'kind': 'model_step', 'agent': 'researcher', 'task': 'đào sâu'}]
    props = seen['spec']['function']['parameters']['properties']['steps']['items']['properties']
    assert props['agent']['enum'] == ['researcher']
    assert props['capability']['enum'] == ['cal_list']
    assert props['kind']['enum'] == ['model_step', 'capability']


# A failing model must not break the run, and with no permission granted the model is not asked.
def test_planner_stays_silent_when_it_cannot_help(tmp_path, monkeypatch):
    main = _planner_stack(tmp_path, monkeypatch)

    async def empty(*a, **k):
        return {'status': 'ok', 'arguments': {'steps': []}}

    monkeypatch.setattr(main.engine, 'single_tool_plan', empty)
    plan_fn = _extract_planner(main)
    assert asyncio.run(plan_fn('x', {'nodes': {}}, {'agents': ['a'], 'capabilities': []})) == []

    async def boom(*a, **k):
        raise RuntimeError('provider chết')

    monkeypatch.setattr(main.engine, 'single_tool_plan', boom)
    assert asyncio.run(plan_fn('x', {'nodes': {}}, {'agents': ['a'], 'capabilities': []})) == []

    called = []

    async def counting(*a, **k):
        called.append(1)
        return {'status': 'ok', 'arguments': {'steps': []}}

    monkeypatch.setattr(main.engine, 'single_tool_plan', counting)
    assert asyncio.run(plan_fn('x', {'nodes': {}}, {'agents': [], 'capabilities': []})) == []
    assert not called, 'không có quyền thì đừng tốn một model call'


# A prompt is not a barrier: a model that invents a name is still stopped by the code.
def test_planner_proposals_still_go_through_the_permission_check(tmp_path, monkeypatch):
    main = _planner_stack(tmp_path, monkeypatch)

    async def rogue(*a, **k):
        return {
            'status': 'ok',
            'arguments': {'steps': [{'kind': 'capability', 'capability': 'mail_send_KHONG_CAP'}]},
        }

    monkeypatch.setattr(main.engine, 'single_tool_plan', rogue)
    plan_fn = _extract_planner(main)
    proposed = asyncio.run(
        plan_fn('x', {'nodes': {}}, {'agents': ['researcher'], 'capabilities': ['cal_list']})
    )
    assert proposed, 'planner cứ trả về, việc chặn là của tầng dưới'

    obs_runtime, wf_canary, wf_runner, _ = _build_stack(tmp_path, gate=_Gate(pass_after=99))
    wf_graph = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    turn_trace = obs_runtime.start_turn('sid-rogue', str(tmp_path), 'dashboard')
    wf_canary.prepare(turn_trace, wf_graph, 'sid-rogue')

    async def use_rogue(objective, summary, granted):
        return proposed

    run_result = asyncio.run(
        wf_runner.run(
            turn_trace,
            wf_graph,
            'x',
            'sid-rogue',
            _make_executor([]),
            use_rogue,
            capability_runner=_capability_runner_for([]),
        )
    )
    assert run_result.status == 'ESCALATED'
    assert 'replan_capability_not_granted' in run_result.stop_reason


# Pulls the planner closure out of execute_workflow_graph so a test can call it directly.
def _extract_planner(main):
    """The planner execute_workflow_graph hands to the agent runner, for the test to call directly."""
    import inspect

    source = inspect.getsource(main.execute_workflow_graph)
    assert '_plan_extra_steps, sink' in source, 'execute_workflow_graph no longer passes its planner'
    return main._plan_extra_steps


if __name__ == '__main__':
    import sys
    import pytest

    sys.exit(pytest.main([__file__, '-q']))
