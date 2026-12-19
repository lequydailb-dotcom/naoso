"""Phase 7: bộ điều phối chỉ đọc (ReadonlyOrchestrator) chạy nhiều lượt đọc song song, lưu checkpoint
mã hoá, resume sau sự cố, và luôn dừng trong ngân sách.

`_stack` và `_prepare` được test_profile_every_saving_level.py dùng lại: giữ tên và cách gọi.
"""

from _paths import SERVER  # noqa: E402,F401

import asyncio
import inspect
import json
import sqlite3
import time

from cryptography.fernet import Fernet

import engine
from capability_executor import CapabilityExecutor
from capability_registry import CapabilityRegistry
from capability_resolver import DeterministicResolver
from context_compiler import ContextCompiler, DeterministicQualityGate
from context_runtime import ObserveRuntime
from evidence_store import EvidenceStore
from readonly_orchestrator import ReadonlyOrchestrator

OBJECTIVE = 'calendar tasks project review status'
QUERY_SCHEMA = {
    'type': 'object',
    'properties': {'query': {'type': 'string'}},
    'required': ['query'],
    'additionalProperties': False,
}
LIST_PROFILE = {
    'id': 'read-lists',
    'source_type': 'mcp',
    'name_pattern': '*_list',
    'excerpt_chars': 800,
    'lease_ttl_seconds': 60,
    'timeout_seconds': 10,
}


def _canary_settings(
    allocation=10_000,
    rolling=500_000,
    max_parallel=2,
    max_task_input=100_000,
    profiles=None,
    min_gain=0.20,
):
    """Cấu hình canary cho orchestrator, mọi giới hạn đặt rộng trừ các tham số test muốn chỉnh."""
    groq_quota = {
        'id': 'groq-priced-test',
        'provider': 'groq',
        'model_pattern': 'llama-*',
        'rolling_tpm': rolling,
        'max_input_tokens': 20_000,
        'reserved_output_tokens': 500,
        'window_seconds': 60,
        'input_cost_per_million': 0.10,
        'output_cost_per_million': 0.20,
    }
    canary = {
        'policy_version': 'test-orchestrator-v1',
        'allocation_basis_points': allocation,
        'channels': ['dashboard'],
        'provider_kinds': ['api'],
        'min_resolver_score': 0.18,
        'max_candidate_manifests': 8,
        'max_cycles': 2,
        'max_total_steps': 4,
        'max_parallel': max_parallel,
        'max_model_rounds': 8,
        'max_evidence': 4,
        'max_task_input_tokens': max_task_input,
        'max_task_output_tokens': 5000,
        'max_cost_usd': 1.0,
        'deadline_seconds': 60,
        'planner_output_tokens': 200,
        'argument_output_tokens': 150,
        'per_evidence_excerpt_chars': 800,
        'min_information_gain': min_gain,
        'quota_profiles': [groq_quota],
        'capability_profiles': [dict(LIST_PROFILE)] if profiles is None else profiles,
    }
    return {'context_runtime': {'mode': 'canary', 'orchestrator_canary': canary}}


def _canary(settings):
    return settings['context_runtime']['orchestrator_canary']


def _read_tools():
    """Ba tool đọc danh sách giống nhau, chỉ khác nguồn."""
    sources = [
        ('calendar', 'calendar project review status schedule list'),
        ('tasks', 'tasks project review status todo list'),
        ('notes', 'notes project review status document list'),
    ]
    return [
        {
            'fn': f'{server}_list',
            'name': f'{server}_list',
            'server': server,
            'description': description,
            'schema': QUERY_SCHEMA,
        }
        for server, description in sources
    ]


def _cipher_pair():
    """Cặp hàm mã hoá và giải mã Fernet; bản mã mang tiền tố 'enc:' để test nhận ra."""
    cipher = Fernet(Fernet.generate_key())
    prefix = 'enc:'

    def encrypt(plain_text):
        token = cipher.encrypt(plain_text.encode())
        return prefix + token.decode()

    def decrypt(sealed):
        token = sealed[len(prefix) :]
        return cipher.decrypt(token.encode()).decode()

    return encrypt, decrypt


def _build_routes(tools, calls, route_call):
    """Mỗi tool một route đọc; mặc định trả kết quả theo tên tool, hoặc chuyển cho route_call."""

    async def echo_read(tool_name, args):
        calls.append((tool_name, dict(args)))
        item = f'{tool_name}:{args.get("query")}'
        return {'source': tool_name, 'items': [item]}

    def make_call(tool_name):
        async def call(args):
            if not route_call:
                return await echo_read(tool_name, args)
            return await route_call(tool_name, args, calls)

        return call

    return {
        tool['name']: {
            'source_type': 'mcp',
            'source_id': tool['server'],
            'effect': 'read',
            'required_mode': 'readonly',
            'health': 'healthy',
            'call': make_call(tool['name']),
        }
        for tool in tools
    }


def _orchestrator(registry, runtime, executor, settings, tools, routes, encrypt, decrypt):
    async def fixed_discovery(_mode, _root):
        return tools, routes

    return ReadonlyOrchestrator(
        registry,
        DeterministicResolver(registry),
        ContextCompiler(registry),
        runtime,
        executor,
        lambda: settings,
        fixed_discovery,
        DeterministicQualityGate(),
        state_encryptor=encrypt,
        state_decryptor=decrypt,
    )


def _evidence_store(runtime, folder, encrypt, decrypt):
    return EvidenceStore(
        runtime, folder, encryptor=encrypt, decryptor=decrypt, ready_check=lambda: True
    )


def _stack(tmp_path, settings=None, route_call=None, crypto=None):
    """Dựng đủ registry, runtime, kho bằng chứng, executor và orchestrator trong tmp_path."""
    if not settings:
        settings = _canary_settings()
    vault = tmp_path / 'brain'
    runtime_dir = tmp_path / 'runtime'
    read_tools = _read_tools()
    call_log = []
    routes = _build_routes(read_tools, call_log, route_call)
    registry = CapabilityRegistry(tmp_path / 'registry')
    registry.refresh_tools(vault, read_tools, routes)
    runtime = ObserveRuntime(runtime_dir, settings_reader=lambda: settings)
    trace = runtime.start_turn('phase7-session', str(vault), 'dashboard')
    # start_turn lấy revision từ registry toàn cục (get_registry()), không phải registry riêng của
    # test. Phải ghi đè cả hai revision: resume so model_profile_revision với registry của nó, nên
    # máy đã từng chạy app thật (bảng model_profiles có dữ liệu) sẽ lệch và test đỏ, còn CI với
    # state dir sạch thì trùng hợp bằng nhau. Lỗi nằm ở dữ liệu ngoài repo, rất khó lần ra.
    trace.registry_revision = registry.revision(vault)
    trace.model_profile_revision = registry.model_revision()
    encrypt, decrypt = crypto if crypto else _cipher_pair()
    evidence = _evidence_store(runtime, runtime_dir, encrypt, decrypt)
    executor = CapabilityExecutor(registry, runtime, evidence)
    parts = {
        'brain': vault,
        'tools': read_tools,
        'routes': routes,
        'registry': registry,
        'runtime': runtime,
        'trace': trace,
        'store': evidence,
        'executor': executor,
        'calls': call_log,
        'encrypt': encrypt,
        'decrypt': decrypt,
        'settings': settings,
    }
    parts['orchestrator'] = _orchestrator(
        registry, runtime, executor, settings, read_tools, routes, encrypt, decrypt
    )
    return parts


def _restarted(stack, tmp_path, crypto):
    """Runtime và orchestrator mới trên cùng thư mục, như sau khi tiến trình khởi động lại."""
    encrypt, decrypt = crypto
    runtime = ObserveRuntime(tmp_path / 'runtime', settings_reader=lambda: stack['settings'])
    store = _evidence_store(runtime, tmp_path / 'runtime', encrypt, decrypt)
    executor = CapabilityExecutor(stack['registry'], runtime, store)
    orchestrator = _orchestrator(
        stack['registry'],
        runtime,
        executor,
        stack['settings'],
        stack['tools'],
        stack['routes'],
        encrypt,
        decrypt,
    )
    return runtime, orchestrator


async def _prepare(stack, actor='actor-7'):
    """Xin orchestrator kế hoạch cho OBJECTIVE trên dashboard, model groq llama-test qua API."""
    orchestrator = stack['orchestrator']
    vault = str(stack['brain'])
    plan = await orchestrator.prepare(
        stack['trace'], OBJECTIVE, vault, 'dashboard', 'groq', 'llama-test', 'api', actor
    )
    return plan


DEFAULT_PLAN = [
    {'id': 'calendar', 'capability_id': '', 'objective': 'calendar review', 'depends_on': []},
    {'id': 'tasks', 'capability_id': '', 'objective': 'tasks review', 'depends_on': []},
]


def _fake_planner(plan_steps=None, invalid=False, call_log=None):
    """Thay engine.single_tool_plan: lập kế hoạch theo plan_steps, điền tham số tool theo tên."""
    templates = plan_steps if plan_steps else DEFAULT_PLAN

    def plan_arguments(spec):
        step_schema = spec['function']['parameters']['properties']['steps']['items']
        allowed_ids = step_schema['properties']['capability_id']['enum']
        if invalid:
            broken_step = {
                'id': 'bad',
                'capability_id': allowed_ids[0],
                'objective': 'bad',
                'depends_on': ['missing'],
            }
            return {'steps': [broken_step], 'completion_criteria': 'invalid dependency'}
        steps = [
            {**template, 'capability_id': allowed_ids[index]}
            for index, template in enumerate(templates[: len(allowed_ids)])
        ]
        return {'steps': steps, 'completion_criteria': 'all reads returned'}

    async def planner(provider, api_key, model, messages, reasoning, spec):
        tool_name = spec['function']['name']
        if call_log is not None:
            call_log.append(tool_name)
        is_plan = tool_name == 'submit_read_plan'
        arguments = plan_arguments(spec) if is_plan else {'query': tool_name}
        tokens_in, tokens_out = (40, 10) if is_plan else (30, 8)
        return {
            'status': 'ok',
            'arguments': arguments,
            'model': model,
            'input': tokens_in,
            'output': tokens_out,
        }

    return planner


def _scripted_answer(*args):
    """Luồng câu trả lời cuối giả: meta (model ở tham số thứ ba), usage, rồi một đoạn chữ."""
    script = [
        {'type': 'meta', 'model': args[2]},
        {'type': 'usage', 'input': 60, 'output': 20},
        {'type': 'text', 'content': 'Tổng hợp project review từ các nguồn đã đọc.'},
    ]

    async def replay():
        for event in script:
            yield event

    return replay()


def _run(stack, plan, emit=None):
    return asyncio.run(stack['orchestrator'].run(plan, 'secret', 'off', emit, _scripted_answer))


def _resume(orchestrator, task_id):
    return asyncio.run(
        orchestrator.resume(
            task_id, 'resume-actor', 'groq', 'llama-test', 'secret', 'off', None, _scripted_answer
        )
    )


def _checkpointed_plan(stack, state_changes=None):
    """Chuẩn bị kế hoạch cho resume-actor, ghi checkpoint đầu; nếu có state_changes thì ghi thêm lần nữa."""
    plan = asyncio.run(_prepare(stack, actor='resume-actor'))
    orchestrator = stack['orchestrator']
    state = orchestrator._initial_state(plan)
    assert orchestrator._checkpoint(plan.trace, state, initialize=True)
    if state_changes is not None:
        state.update(state_changes)
        assert orchestrator._checkpoint(plan.trace, state)
    return plan, state


def _saved_state(stack, task_id):
    checkpoint = stack['runtime'].load_orchestrator_checkpoint(task_id)
    return json.loads(stack['decrypt'](checkpoint['checkpoint']['state_encrypted']))


def _overdue_state():
    """Trạng thái của task bị gián đoạn rất lâu: deadline đã qua một giờ."""
    return {'deadline_at': time.time() - 3600, 'status': 'EXECUTING'}


def test_defaults_ship_off_and_migration_adds_needed_storage(tmp_path):
    import config

    canary_block = config._DEFAULT['context_runtime']['orchestrator_canary']
    assert canary_block['allocation_basis_points'] == 0
    assert canary_block['capability_profiles'] == []
    runtime = ObserveRuntime(tmp_path, settings_reader=lambda: _canary_settings())
    runtime._conn()
    db = sqlite3.connect(tmp_path / 'runtime.db')
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert 'runtime_checkpoints' in tables
    task_columns = {row[1] for row in db.execute('PRAGMA table_info(runtime_tasks)')}
    assert {'objective_encrypted', 'active_state_encrypted', 'orchestration_status'} <= task_columns


def test_prepare_needs_several_allowed_reads_and_defers_tool_schemas(tmp_path):
    stack = _stack(tmp_path)
    plan = asyncio.run(_prepare(stack))
    assert plan.action == 'execute' and plan.execution_path == 'orchestrator'
    assert len(plan.candidates) >= 2 and plan.estimated_input_tokens > 0
    assert plan.estimated_cost_usd <= plan.policy.max_cost_usd
    assert not stack['calls']
    manifest_keys = ('capability_id', 'name', 'summary', 'capability_revision', 'score')
    manifests = [
        {key: candidate.get(key) for key in manifest_keys} for candidate in plan.candidates
    ]
    compiled = stack['orchestrator'].compiler.compile_orchestrator_plan(
        plan.compile_request, manifests, [], 2
    )
    wire = json.dumps(compiled.capsule.rendered_request, ensure_ascii=False)
    assert 'submit_read_plan' in wire
    # Vòng lập kế hoạch chưa nạp schema tham số thật của tool MCP.
    assert '"query"' not in wire


def test_parallel_reads_checkpoint_and_cite_their_evidence(tmp_path, monkeypatch):
    concurrency = {'now': 0, 'peak': 0}

    async def slow_read(name, args, calls):
        calls.append((name, dict(args)))
        concurrency['now'] += 1
        concurrency['peak'] = max(concurrency['peak'], concurrency['now'])
        await asyncio.sleep(0.03)
        concurrency['now'] -= 1
        return {'source': name, 'items': [name + ' result']}

    stack = _stack(tmp_path, route_call=slow_read)
    monkeypatch.setattr(engine, 'single_tool_plan', _fake_planner())
    plan = asyncio.run(_prepare(stack))
    emitted = []

    async def emit(kind, payload):
        emitted.append((kind, payload))

    result = _run(stack, plan, emit)
    assert result.status == 'COMPLETED'
    assert result.model_rounds == 4
    assert len(stack['calls']) == 2 and concurrency['peak'] == 2
    assert len(result.evidence_refs) == 2 and all(
        ref in result.text for ref in result.evidence_refs
    )
    assert [kind for kind, _payload in emitted].count('tool_call') == 2
    state = _saved_state(stack, plan.trace.task_id)
    assert state['status'] == 'COMPLETED' and state['model_rounds'] == 4
    assert state['budget']['used_cost_usd'] > 0


def test_checkpoint_never_stores_objective_or_arguments_in_clear(tmp_path, monkeypatch):
    stack = _stack(tmp_path)
    monkeypatch.setattr(engine, 'single_tool_plan', _fake_planner())
    plan = asyncio.run(_prepare(stack, actor='private-actor'))
    _run(stack, plan)
    database_bytes = (tmp_path / 'runtime' / 'runtime.db').read_bytes()
    assert b'calendar tasks project review status' not in database_bytes
    assert b'"query":"calendar_list"' not in database_bytes
    task = stack['runtime'].get_task(plan.trace.task_id)
    assert task['objective_encrypted'].startswith('enc:')
    assert task['active_state_encrypted'].startswith('enc:')


def test_resume_picks_up_a_finished_read_instead_of_calling_again(tmp_path, monkeypatch):
    crypto = _cipher_pair()
    stack = _stack(tmp_path, crypto=crypto)
    plan, state = _checkpointed_plan(stack)
    capability = plan.candidates[0]
    capability_id = capability['capability_id']
    child = stack['runtime'].create_child_step(plan.trace, 'read', 'objective-hash')
    running_step = {
        'id': 'resume-read',
        'capability_id': capability_id,
        'objective': 'calendar review',
        'depends_on': [],
        'status': 'RUNNING',
        'child_step_id': child.step_id,
        'evidence_ref': '',
        'error_code': '',
        'attempt': 1,
    }
    state.update(
        cycle=1, status='EXECUTING', used_capability_ids=[capability_id], steps=[running_step]
    )
    assert stack['orchestrator']._checkpoint(plan.trace, state)
    executor = stack['executor']
    lease = executor.issue_lease(
        child, 'resume-actor', str(stack['brain']), capability, plan.profiles[capability_id]
    )
    read_call = plan.routes[capability_id]['call']
    invocation = asyncio.run(
        executor.invoke(child, 'resume-actor', lease, {'query': 'calendar_list'}, read_call)
    )
    assert invocation.status == 'SUCCEEDED' and len(stack['calls']) == 1
    task_id = plan.trace.task_id
    stack['runtime'].close()

    runtime, orchestrator = _restarted(stack, tmp_path, crypto)
    monkeypatch.setattr(engine, 'single_tool_plan', _fake_planner(call_log=[]))
    result = _resume(orchestrator, task_id)
    assert result.status == 'COMPLETED' and len(stack['calls']) == 1
    reconciled = [
        event
        for event in runtime.list_events(task_id)
        if event['event_type'] == 'orchestrator.resume_reconciled'
    ]
    assert reconciled and reconciled[-1]['payload']['recovered_steps'] == 1


def test_resume_stops_when_a_quota_rule_changed_under_the_same_id(tmp_path):
    """Sửa giá hay TPM mà để nguyên `id` thì resume phải dừng, không lặng lẽ dùng giá mới."""
    crypto = _cipher_pair()
    stack = _stack(tmp_path, crypto=crypto)
    plan, _state = _checkpointed_plan(stack)
    task_id = plan.trace.task_id
    stack['runtime'].close()

    # Người vận hành đổi đơn giá nhưng giữ id rule và policy_version.
    _canary(stack['settings'])['quota_profiles'][0]['input_cost_per_million'] = 9.99
    _runtime, orchestrator = _restarted(stack, tmp_path, crypto)
    try:
        _resume(orchestrator, task_id)
        raise AssertionError('resume phải từ chối khi nội dung quota rule đã đổi')
    except ValueError as exc:
        assert 'quota_rule_mismatch' in str(exc)
    assert not stack['calls']


def test_invalid_plan_twice_fails_fast_without_reading(tmp_path, monkeypatch):
    stack = _stack(tmp_path)
    model_calls = []
    monkeypatch.setattr(
        engine, 'single_tool_plan', _fake_planner(invalid=True, call_log=model_calls)
    )
    plan = asyncio.run(_prepare(stack))
    result = _run(stack, plan)
    assert result.status == 'FAILED'
    assert result.stop_reason == 'repeated_failure'
    assert model_calls == ['submit_read_plan', 'submit_read_plan']
    assert not stack['calls'] and not result.evidence_refs


def test_task_budget_refuses_up_front(tmp_path, monkeypatch):
    stack = _stack(tmp_path, settings=_canary_settings(max_task_input=1000))
    model_calls = []
    monkeypatch.setattr(engine, 'single_tool_plan', _fake_planner(call_log=model_calls))
    plan = asyncio.run(_prepare(stack))
    assert plan.action == 'reject' and plan.reason == 'task_budget_preflight_rejected'
    assert not model_calls and not stack['calls']
    db = sqlite3.connect(tmp_path / 'runtime' / 'runtime.db')
    assert db.execute('SELECT COUNT(*) FROM runtime_checkpoints').fetchone()[0] == 0


def test_little_new_information_ends_the_task_without_a_second_cycle(tmp_path, monkeypatch):
    async def same_answer(name, args, calls):
        calls.append((name, dict(args)))
        return {'same_verified_fact': True}

    stack = _stack(tmp_path, settings=_canary_settings(min_gain=0.75), route_call=same_answer)
    model_calls = []
    monkeypatch.setattr(engine, 'single_tool_plan', _fake_planner(call_log=model_calls))
    plan = asyncio.run(_prepare(stack))
    result = _run(stack, plan)
    assert result.stop_reason == 'marginal_information_gain'
    assert model_calls.count('submit_read_plan') == 1
    assert len(stack['calls']) == 2


def test_writes_and_unpriced_models_stay_on_the_legacy_path(tmp_path):
    write_stack = _stack(tmp_path / 'write')
    write_plan = asyncio.run(
        write_stack['orchestrator'].prepare(
            write_stack['trace'],
            'delete calendar and tasks',
            str(write_stack['brain']),
            'dashboard',
            'groq',
            'llama-test',
            'api',
            'actor',
        )
    )
    assert write_plan.action == 'legacy'

    unpriced = _canary_settings()
    _canary(unpriced)['quota_profiles'][0].pop('input_cost_per_million')
    unpriced_plan = asyncio.run(_prepare(_stack(tmp_path / 'price', settings=unpriced)))
    assert (
        unpriced_plan.action == 'legacy' and unpriced_plan.reason == 'task_budget_metadata_unknown'
    )


def test_parallel_and_sequential_runs_collect_the_same_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, 'single_tool_plan', _fake_planner())
    evidence_hashes = []
    for parallel in (1, 2):
        stack = _stack(tmp_path / str(parallel), settings=_canary_settings(max_parallel=parallel))
        result = _run(stack, asyncio.run(_prepare(stack)))
        state = _saved_state(stack, result.task_id)
        evidence_hashes.append(sorted(item['content_hash'] for item in state['evidence']))
    assert evidence_hashes[0] == evidence_hashes[1] and len(evidence_hashes[0]) == 2


def test_main_adapter_sends_one_buffered_answer_with_task_id(tmp_path, monkeypatch):
    import main

    stack = _stack(tmp_path)
    monkeypatch.setattr(engine, 'single_tool_plan', _fake_planner())
    plan = asyncio.run(_prepare(stack))
    monkeypatch.setattr(main, '_READONLY_ORCHESTRATOR', stack['orchestrator'])
    monkeypatch.setattr(main, '_api_stream', _scripted_answer)
    monkeypatch.setattr(main, '_CONTEXT_RUNTIME', stack['runtime'])
    monkeypatch.setattr(main.usage_store, 'record', lambda *args, **kwargs: None)

    class RecordingSocket:
        def __init__(self):
            self.events = []

        async def send_text(self, raw):
            self.events.append(json.loads(raw))

    socket = RecordingSocket()
    text, model = asyncio.run(
        main._execute_readonly_orchestrator(
            plan, 'groq', 'secret', 'llama-test', 'off', socket, 'session', stack['trace']
        )
    )
    responses = [event for event in socket.events if event['type'] == 'response']
    assert text and model == 'llama-test' and len(responses) == 1
    assert responses[0]['task_id'] == stack['trace'].task_id
    assert len(responses[0]['evidence_refs']) == 2
    adapter_source = inspect.getsource(main._execute_readonly_orchestrator)
    assert '_api_stream_mcp' not in adapter_source and 'compaction.' not in adapter_source


def test_resume_after_long_downtime_gets_more_time(tmp_path, monkeypatch):
    """Deadline tính từ lúc tạo task. Nếu không gia hạn thì cứ chết lâu hơn deadline là resume vô
    dụng, mà resume tồn tại chính là để tránh việc đó."""
    crypto = _cipher_pair()
    stack = _stack(tmp_path, crypto=crypto)
    plan, _state = _checkpointed_plan(stack, _overdue_state())
    task_id = plan.trace.task_id
    stack['runtime'].close()

    runtime, orchestrator = _restarted(stack, tmp_path, crypto)
    monkeypatch.setattr(engine, 'single_tool_plan', _fake_planner(call_log=[]))
    result = _resume(orchestrator, task_id)
    assert result.stop_reason != 'batch_budget_or_quota', 'phải gia hạn, không chặn ngay'
    events = runtime.list_events(task_id)
    assert any(event['event_type'] == 'orchestrator.deadline_extended' for event in events)


def test_deadline_can_only_be_extended_a_limited_number_of_times(tmp_path, monkeypatch):
    """Resume liên tục không được giữ cho một task hỏng sống mãi."""
    crypto = _cipher_pair()
    settings = _canary_settings()
    _canary(settings)['max_deadline_extensions'] = 0
    stack = _stack(tmp_path, settings=settings, crypto=crypto)
    plan, _state = _checkpointed_plan(stack, _overdue_state())

    monkeypatch.setattr(engine, 'single_tool_plan', _fake_planner(call_log=[]))
    result = _resume(stack['orchestrator'], plan.trace.task_id)
    assert result.status == 'FAILED'
    assert result.stop_reason == 'deadline_extension_budget_exhausted'


if __name__ == '__main__':
    # CI chạy từng file như một script, không qua pytest. Không có khối này thì file chỉ khai báo
    # hàm rồi thoát 0: nhìn như xanh mà chưa chạy assert nào.
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
