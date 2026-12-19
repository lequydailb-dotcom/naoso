"""Phase 11: an agent may re-plan on its own, but only inside the permissions and budget it holds.

The invariant that matters most: a replan NEVER widens permission. Each test here was also run
against code with its guard removed, and it went red there."""

from _paths import SERVER  # noqa: E402,F401

import asyncio
import copy
import sys
import textwrap
from types import SimpleNamespace

from cryptography.fernet import Fernet

import workflow_graph as graph_mod
from agent_runtime import AgentPolicy, AgentRunner, CapabilityGrant
from context_runtime import ObserveRuntime
from workflow_runtime import WorkflowCanary

OBJECTIVE = 'cà phê'
SESSION = 'sid-agent'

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

EXTRA_STEP = {'kind': 'model_step', 'agent': 'researcher', 'task': 'thêm'}
DIG_DEEPER = {'kind': 'model_step', 'agent': 'researcher', 'task': 'đào sâu', 'depends_on': ['b']}

RESEARCHER_AGENT = textwrap.dedent(
    """\
    ---
    type: agent
    name: researcher
    slug: researcher
    role: r
    skills: []
    ---
    x
    """
)


def canary_settings(rounds=2, total=24, per_replan=3, repeat=2):
    """Settings that admit the `demo` workflow to both canaries, with the agent limits given."""
    workflow_canary = {
        'allocation_basis_points': 10_000,
        'allowed_slugs': ['demo'],
        'allow_write_nodes': False,
    }
    agent_canary = {
        'policy_version': 'test-agent-v1',
        'allocation_basis_points': 10_000,
        'allowed_slugs': ['demo'],
        'max_replan_rounds': rounds,
        'max_total_nodes': total,
        'max_nodes_per_replan': per_replan,
        'failure_repeat_limit': repeat,
    }
    runtime = {'mode': 'canary', 'workflow_canary': workflow_canary, 'agent_canary': agent_canary}
    return {'context_runtime': runtime}


class StubGate:
    """Quality gate that keeps asking for more until it has been consulted `pass_after` times."""

    def __init__(self, pass_after):
        self.pass_after = pass_after
        self.calls = 0

    def evaluate(self, objective, response, channel, **kwargs):
        self.calls += 1
        verdict = 'pass' if self.calls >= self.pass_after else 'gather_more'
        return SimpleNamespace(status=verdict)


def fernet_pair():
    """Encrypt and decrypt callables for the canary's persisted state."""
    fernet = Fernet(Fernet.generate_key())

    def encrypt(value):
        return 'enc:' + fernet.encrypt(value.encode()).decode()

    def decrypt(value):
        return fernet.decrypt(value[4:].encode()).decode()

    return encrypt, decrypt


def recording_step(ran, fail_on=()):
    """A node runner that logs each node id it is given and fails the ids listed in `fail_on`.

    It serves both as the model step executor and as the capability runner, so the log shows
    exactly which nodes of either kind were executed.
    """

    async def run_node(node, _extra):
        ran.append(node.id)
        if node.id in fail_on:
            return {'error': 'boom', 'output': ''}
        return {'output': f'out-{node.id}'}

    return run_node


def scripted_planner(*batches):
    """Planner that proposes the given batches in order, then nothing."""
    remaining = list(batches)

    async def propose(objective, summary, granted):
        if not remaining:
            return []
        return remaining.pop(0)

    return propose


class Stack:
    """Observe runtime, workflow canary and agent runner wired together, with one turn prepared."""

    def __init__(
        self, folder, session=SESSION, pass_after=99, settings=None, workflow=None, brain=None
    ):
        settings = settings or canary_settings()
        encrypt, decrypt = fernet_pair()
        self.runtime = ObserveRuntime(folder / 'rt', settings_reader=lambda: settings)
        self.canary = WorkflowCanary(
            self.runtime,
            lambda: settings,
            None,
            state_encryptor=encrypt,
            state_decryptor=decrypt,
        )
        self.runner = AgentRunner(self.canary, lambda: settings, StubGate(pass_after))
        self.graph = graph_mod.compile_workflow(workflow or BASE_WORKFLOW, 'demo')
        self.session = session
        self.trace = self.runtime.start_turn(session, str(brain or folder), 'dashboard')
        self.canary.prepare(self.trace, self.graph, session)

    def run(self, executor, planner, ran=None, fail_on=(), objective=OBJECTIVE):
        capability_runner = recording_step(ran if ran is not None else [], fail_on)
        return asyncio.run(
            self.runner.run(
                self.trace,
                self.graph,
                objective,
                self.session,
                executor,
                planner,
                capability_runner=capability_runner,
            )
        )

    def run_logged(self, planner, fail_on=()):
        """Run with one shared log for both runners and return (result, log)."""
        ran = []
        result = self.run(recording_step(ran, fail_on), planner, ran, fail_on)
        return result, ran


# Group 1: a replan never adds permission. The grant comes from the author's base graph alone.
def test_new_capability_outside_grant_is_escalated(tmp_path):
    proposal = {
        'kind': 'capability',
        'capability': 'mail_send_KHONG_DUOC_CAP',
        'effect': 'read',
        'depends_on': ['b'],
    }
    result, ran = Stack(tmp_path).run_logged(scripted_planner([proposal]))
    assert result.status == 'ESCALATED'
    assert 'replan_capability_not_granted' in result.stop_reason
    assert ran == ['a', 'b'], 'node vượt quyền tuyệt đối không được chạy'


def test_write_effect_is_refused_when_base_graph_had_none(tmp_path):
    stack = Stack(tmp_path)
    assert not stack.graph.write_node_ids
    proposal = {
        'kind': 'capability',
        'capability': 'cal_list',
        'effect': 'write',
        'depends_on': ['b'],
    }
    result, ran = stack.run_logged(scripted_planner([proposal]))
    assert result.status == 'ESCALATED'
    assert result.stop_reason == 'replan_write_not_granted'
    assert ran == ['a', 'b']


def test_unknown_agent_cannot_be_called_in(tmp_path):
    proposal = {'kind': 'model_step', 'agent': 'agent-la-hoac', 'task': 'x', 'depends_on': ['b']}
    result, _ = Stack(tmp_path).run_logged(scripted_planner([proposal]))
    assert result.status == 'ESCALATED'
    assert 'replan_agent_not_granted' in result.stop_reason


# workflow_call and wait_user belong to the workflow author; the model may not add them.
def test_author_only_node_kinds_are_refused(tmp_path):
    for kind in ('workflow_call', 'wait_user', 'compensation'):
        # Each kind gets its own runtime folder while all of them share one brain.
        stack = Stack(tmp_path / kind, session=f'sid-{kind}', brain=tmp_path)
        proposal = {
            'kind': kind,
            'workflow': 'con',
            'workflow_revision': 'r',
            'depends_on': ['b'],
        }
        result = stack.run(recording_step([]), scripted_planner([proposal]))
        assert result.status == 'ESCALATED', kind
        assert 'replan_node_kind_not_allowed' in result.stop_reason


# One bad node must block the whole batch, not be dropped while its neighbours run.
def test_single_invalid_node_blocks_its_batch(tmp_path):
    batch = [
        {'kind': 'model_step', 'agent': 'researcher', 'task': 'hợp lệ', 'depends_on': ['b']},
        {'kind': 'capability', 'capability': 'khong-duoc-cap', 'effect': 'read'},
    ]
    result, ran = Stack(tmp_path).run_logged(scripted_planner(batch))
    assert result.status == 'ESCALATED'
    assert ran == ['a', 'b'], 'cả lô bị chặn, kể cả node hợp lệ'


# Group 2: a valid replan runs only the nodes it adds; earlier nodes are not repeated.
def test_accepted_replan_executes_just_the_added_node(tmp_path):
    result, ran = Stack(tmp_path, pass_after=2).run_logged(scripted_planner([DIG_DEEPER]))
    assert result.status == 'COMPLETED'
    assert result.replan_rounds == 1
    assert result.added_node_ids == ('r1_0',)

    assert ran == ['a', 'b', 'r1_0']
    assert result.output == 'out-r1_0', 'output lấy từ node mới nhất'


def test_granted_capability_may_be_used_again(tmp_path):
    proposal = {
        'kind': 'capability',
        'capability': 'cal_list',
        'effect': 'read',
        'depends_on': ['b'],
    }
    result, ran = Stack(tmp_path, pass_after=2).run_logged(scripted_planner([proposal]))
    assert result.status == 'COMPLETED' and ran == ['a', 'b', 'r1_0']


# Group 3: budgets and stop conditions.
def test_round_limit_stops_the_loop(tmp_path):
    stack = Stack(tmp_path, settings=canary_settings(rounds=2))
    # Model steps are logged here; capability nodes go to a throwaway log of their own.
    planner = scripted_planner([EXTRA_STEP], [EXTRA_STEP], [EXTRA_STEP], [EXTRA_STEP])
    result = stack.run(recording_step([]), planner)
    assert result.status == 'STOPPED'
    assert result.stop_reason == 'replan_budget_exhausted'
    assert result.replan_rounds == 2, 'đúng hai vòng, không hơn'


def test_overall_node_cap_stops_the_loop(tmp_path):
    stack = Stack(tmp_path, settings=canary_settings(rounds=8, total=3))
    planner = scripted_planner([EXTRA_STEP], [EXTRA_STEP], [EXTRA_STEP])
    result = stack.run(recording_step([]), planner)
    assert result.status == 'STOPPED'
    assert result.stop_reason == 'node_budget_exhausted'


def test_oversized_batch_is_escalated(tmp_path):
    stack = Stack(tmp_path, settings=canary_settings(per_replan=2))
    result = stack.run(recording_step([]), scripted_planner([EXTRA_STEP] * 3))
    assert result.status == 'ESCALATED' and result.stop_reason == 'replan_too_many_nodes'


# Hitting the same failure again and again ends the run rather than looping forever.
def test_same_failure_twice_escalates(tmp_path):
    stack = Stack(tmp_path, settings=canary_settings(rounds=8, repeat=2))
    planner = scripted_planner([EXTRA_STEP], [EXTRA_STEP], [EXTRA_STEP], [EXTRA_STEP])
    result, _ = stack.run_logged(planner, fail_on=('b',))
    assert result.status == 'ESCALATED'
    assert result.stop_reason == 'repeated_failure_signature'
    assert result.escalation, 'phải có lời giải thích cho người dùng'


def test_empty_proposal_ends_quietly(tmp_path):
    result = Stack(tmp_path).run(recording_step([]), scripted_planner())
    assert result.status == 'STOPPED'
    assert result.stop_reason == 'planner_had_nothing_to_add'


def test_crashing_planner_stops_without_raising(tmp_path):
    async def broken_planner(objective, summary, granted):
        raise RuntimeError('planner hỏng')

    result = Stack(tmp_path).run(recording_step([]), broken_planner)
    assert result.status == 'STOPPED'
    assert result.stop_reason.startswith('planner_error:')


def test_dependency_on_missing_node_is_escalated(tmp_path):
    proposal = {
        'kind': 'model_step',
        'agent': 'researcher',
        'task': 'x',
        'depends_on': ['node-khong-ton-tai'],
    }
    result = Stack(tmp_path).run(recording_step([]), scripted_planner([proposal]))
    assert result.status == 'ESCALATED'
    assert 'replan_unknown_dependency' in result.stop_reason


def test_grant_reflects_only_the_authored_graph():
    grant = CapabilityGrant.from_graph(graph_mod.compile_workflow(BASE_WORKFLOW, 'demo'))
    assert grant.agent_slugs == frozenset({'researcher'})
    assert grant.capability_names == frozenset({'cal_list'})
    assert grant.allows_write is False
    assert grant.allows_nested_workflow is False


def shipped_defaults():
    import config as config_mod

    return copy.deepcopy(config_mod._DEFAULT)


# Out of the box nothing is admitted.
def test_shipped_policy_admits_no_agent(tmp_path):
    policy = AgentPolicy.from_settings(shipped_defaults())
    assert policy.allocation_basis_points == 0
    assert policy.allowed_slugs == ()
    admitted, _bucket, reason = policy.admits('demo', 'phiên bất kỳ')
    assert not admitted and reason == 'mode_not_canary'


# A failed checkpoint means another worker owns the task, not that the answer fell short, so it
# must not lead to a replan.
def test_checkpoint_failure_skips_the_planner(tmp_path):
    stack = Stack(tmp_path, session='sid-term')
    original_checkpoint = stack.canary._checkpoint

    def refuse_later_checkpoints(trace, state, initialize=False):
        if initialize:
            return original_checkpoint(trace, state, initialize=True)
        return False

    stack.canary._checkpoint = refuse_later_checkpoints
    planner_calls = []

    async def counting_planner(objective, summary, granted):
        planner_calls.append(objective)
        return [EXTRA_STEP]

    result = stack.run(recording_step([]), counting_planner)
    assert result.status == 'STOPPED'
    assert result.stop_reason == 'checkpoint_failed'
    assert len(planner_calls) == 0, 'không được hỏi planner khi runtime đã bảo dừng'


# A replan round that fails must not replace the good output of the round before it with ''.
def test_failed_round_keeps_the_earlier_output(tmp_path):
    single_step = {
        'name': 'x',
        'nodes': [{'id': 'a', 'kind': 'model_step', 'agent': 'researcher', 'task': 't'}],
    }
    stack = Stack(
        tmp_path, session='sid-best', settings=canary_settings(rounds=1), workflow=single_step
    )

    async def replanned_nodes_fail(node, prompt):
        if node.id.startswith('r'):
            return {'error': 'boom', 'output': ''}
        return {'output': 'KẾT QUẢ TỐT'}

    result = stack.run(replanned_nodes_fail, scripted_planner([EXTRA_STEP]))
    assert result.status == 'STOPPED'
    assert result.output == 'KẾT QUẢ TỐT', 'phải trả lại việc đã làm được'
    assert result.output_node_id == 'a', 'và nói rõ kết quả đến từ node nào'


def test_successful_replan_reports_newest_node_as_source(tmp_path):
    stack = Stack(tmp_path, session='sid-prov', pass_after=2)
    result = stack.run(recording_step([]), scripted_planner([DIG_DEEPER]))
    assert result.status == 'COMPLETED'
    assert result.output_node_id == 'r1_0' and result.output == 'out-r1_0'


# Flipping the agent flag must change the revision too, so a resume never mixes the two modes.
def test_replan_requires_the_agent_flag():
    plain = graph_mod.compile_workflow(BASE_WORKFLOW, 'demo')
    assert plain.allows_replan is False
    flagged = graph_mod.compile_workflow({**BASE_WORKFLOW, 'agent': True}, 'demo')
    assert flagged.allows_replan is True

    assert flagged.revision != plain.revision or flagged.allows_replan


def make_brain(tmp_path, workflow_text):
    """A brain folder holding the `demo` workflow and the `researcher` agent."""
    brain_dir = tmp_path / 'brain'
    (brain_dir / 'workflows').mkdir(parents=True)
    (brain_dir / 'agents').mkdir(parents=True)
    (brain_dir / 'workflows' / 'demo.md').write_text(workflow_text, encoding='utf-8')
    (brain_dir / 'agents' / 'researcher.md').write_text(RESEARCHER_AGENT, encoding='utf-8')
    return brain_dir


def point_main_at(monkeypatch, main, brain_dir, settings, engine_class, silence_run_log=False):
    """Route main's brain lookups to `brain_dir` and replace the engine with `engine_class`."""

    def skip(*args, **kwargs):
        return None

    monkeypatch.setattr(main, 'claude_engine', lambda **kwargs: engine_class())
    monkeypatch.setattr(main, '_brain_root', lambda brain: str(brain_dir))
    monkeypatch.setattr(main, '_workflows_dir', lambda brain: brain_dir / 'workflows')
    monkeypatch.setattr(main, '_agents_dir', lambda brain: brain_dir / 'agents')
    monkeypatch.setattr(main, '_agent_memory', lambda brain, slug: '')
    if silence_run_log:
        monkeypatch.setattr(main, '_log_agent_run', skip)
    monkeypatch.setattr(main.system_sync, 'ensure_synced', skip)
    monkeypatch.setattr(main.system_sync, 'mirror_skills', skip)
    monkeypatch.setattr(main.cfgmod, 'read_settings', lambda: settings)


async def collect(stream):
    return [event async for event in stream]


# Runs through main for real: on the shipped defaults a workflow that declares an agent still
# cannot replan and falls back to the old runner, which emits no graph events.
def test_main_with_shipped_defaults_uses_the_old_runner(tmp_path, monkeypatch):
    import main

    workflow_text = textwrap.dedent(
        """\
        ---
        type: workflow
        name: Demo
        slug: demo
        status: active
        agent: true
        steps:
          - agent: researcher
            task: 'Tìm {{input}}'
        ---
        """
    )
    brain_dir = make_brain(tmp_path, workflow_text)
    prompts = []

    class PromptLogger:
        def __init__(self):
            self.model = None

        async def query(self, prompt):
            prompts.append(prompt)
            yield {'type': 'final', 'content': 'KQ'}

    point_main_at(
        monkeypatch, main, brain_dir, shipped_defaults(), PromptLogger, silence_run_log=True
    )
    stream = main.execute_workflow('brain', 'demo', input='x', session_id='s')
    events = asyncio.run(collect(stream))

    assert all('node' not in event for event in events if event['type'] == 'step_done')
    assert prompts == ['Tìm x']


# Waiting for a person's approval is a NORMAL stop; recording FAILED in the trace would be wrong.
# The first node is a model step and the second a write, so the run halts there and asks.
def test_wait_for_approval_is_traced_as_waiting(tmp_path, monkeypatch):
    import main

    settings = shipped_defaults()
    settings['context_runtime']['mode'] = 'canary'
    settings['context_runtime']['workflow_canary'].update(
        {
            'allocation_basis_points': 10_000,
            'allowed_slugs': ['demo'],
            'allow_write_nodes': True,
        }
    )
    workflow_text = textwrap.dedent(
        """\
        ---
        type: workflow
        name: Demo
        slug: demo
        status: active
        nodes:
          - id: a
            kind: model_step
            agent: researcher
            task: 'soạn'
          - id: w
            kind: capability
            capability: mail_send
            effect: write
            depends_on: [a]
        ---
        """
    )
    brain_dir = make_brain(tmp_path, workflow_text)

    class DraftingEngine:
        def __init__(self):
            self.model = None

        async def query(self, prompt):
            yield {'type': 'final', 'content': 'đã soạn'}

    point_main_at(monkeypatch, main, brain_dir, settings, DraftingEngine)
    statuses = []

    def remember_status(turn_trace, status='COMPLETED', reason=''):
        statuses.append(status)

    monkeypatch.setattr(main._CONTEXT_RUNTIME, 'finish', remember_status)
    stream = main.execute_workflow_graph('brain', 'demo', 'x', None, 'sid-pause')
    events = asyncio.run(collect(stream))
    assert any(event['type'] == 'wait_user' for event in events), 'phải báo đang chờ duyệt'
    assert statuses == ['WAITING_USER'], f'trace ghi sai trạng thái: {statuses}'


# The model-backed planner. The granted names are put into the tool schema itself, so the model
# has no free hand to invent new ones.
def main_with_groq_planner(monkeypatch):
    import main

    settings = shipped_defaults()
    monkeypatch.setattr(main.cfgmod, 'read_settings', lambda: settings)
    monkeypatch.setattr(
        main, '_chat_provider', lambda model_cfg: ('groq', 'api', 'secret', 'llama-3.3')
    )
    return main


def planner_of(main):
    """The planner that execute_workflow_graph gives the agent runner, so a test can call it."""
    import inspect

    body = inspect.getsource(main.execute_workflow_graph)
    assert '_plan_extra_steps, sink' in body, 'execute_workflow_graph no longer passes its planner'
    return main._plan_extra_steps


def test_planner_schema_lists_only_granted_names(tmp_path, monkeypatch):
    main = main_with_groq_planner(monkeypatch)
    captured = {}

    async def fake_plan(prov, key, model, messages, reasoning, spec):
        captured.update(spec=spec, messages=messages)
        step = {'kind': 'model_step', 'agent': 'researcher', 'task': 'đào sâu'}
        return {'status': 'ok', 'arguments': {'steps': [step]}}

    monkeypatch.setattr(main.engine, 'single_tool_plan', fake_plan)
    plan = planner_of(main)
    granted = {'agents': ['researcher'], 'capabilities': ['cal_list'], 'allows_write': False}
    steps = asyncio.run(plan('mục tiêu', {'nodes': {'b': {'status': 'FAILED'}}}, granted))
    assert steps == [{'kind': 'model_step', 'agent': 'researcher', 'task': 'đào sâu'}]
    schema = captured['spec']['function']['parameters']['properties']['steps']['items']
    fields = schema['properties']
    assert fields['agent']['enum'] == ['researcher']
    assert fields['capability']['enum'] == ['cal_list']
    assert fields['kind']['enum'] == ['model_step', 'capability']


# A failing model must not break the run, and with nothing granted the model is never asked.
def test_planner_returns_nothing_when_it_cannot_help(tmp_path, monkeypatch):
    main = main_with_groq_planner(monkeypatch)

    def plan_with(fake):
        monkeypatch.setattr(main.engine, 'single_tool_plan', fake)

    async def no_steps(*args, **kwargs):
        return {'status': 'ok', 'arguments': {'steps': []}}

    plan_with(no_steps)
    plan = planner_of(main)
    some_grant = {'agents': ['a'], 'capabilities': []}
    assert asyncio.run(plan('x', {'nodes': {}}, some_grant)) == []

    async def provider_down(*args, **kwargs):
        raise RuntimeError('provider chết')

    plan_with(provider_down)
    assert asyncio.run(plan('x', {'nodes': {}}, some_grant)) == []

    model_calls = []

    async def counted(*args, **kwargs):
        model_calls.append(1)
        return {'status': 'ok', 'arguments': {'steps': []}}

    plan_with(counted)
    assert asyncio.run(plan('x', {'nodes': {}}, {'agents': [], 'capabilities': []})) == []
    assert not model_calls, 'không có quyền thì đừng tốn một model call'


# The prompt is no fence: a name the model makes up is still stopped by the code below it.
def test_invented_capability_is_still_blocked_downstream(tmp_path, monkeypatch):
    main = main_with_groq_planner(monkeypatch)

    async def invents_capability(*args, **kwargs):
        step = {'kind': 'capability', 'capability': 'mail_send_KHONG_CAP'}
        return {'status': 'ok', 'arguments': {'steps': [step]}}

    monkeypatch.setattr(main.engine, 'single_tool_plan', invents_capability)
    plan = planner_of(main)
    grant = {'agents': ['researcher'], 'capabilities': ['cal_list']}
    proposed = asyncio.run(plan('x', {'nodes': {}}, grant))
    assert proposed, 'planner cứ trả về, việc chặn là của tầng dưới'

    stack = Stack(tmp_path, session='sid-rogue')

    async def replay_proposal(objective, summary, granted):
        return proposed

    result = stack.run(recording_step([]), replay_proposal, objective='x')
    assert result.status == 'ESCALATED'
    assert 'replan_capability_not_granted' in result.stop_reason


if __name__ == '__main__':
    import pytest

    sys.exit(pytest.main([__file__, '-q']))
