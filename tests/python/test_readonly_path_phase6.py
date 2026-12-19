"""Phase 6: the read-only fast path, from admission and leases down to evidence and the main loop."""

from _paths import SERVER  # noqa: E402,F401

import asyncio
import inspect
import json
import sqlite3
from types import SimpleNamespace

from cryptography.fernet import Fernet

from capability_executor import CapabilityExecutor
from capability_registry import CapabilityRegistry
from capability_resolver import DeterministicResolver
from context_compiler import CompileRequest, ContextCompiler, DeterministicQualityGate
from context_runtime import ObserveRuntime
from evidence_store import EvidenceStore
from readonly_path_runtime import ReadonlyPathCanary

CALENDAR_ASK = 'calendar list today events'

DEFAULT_PROFILE = {
    'id': 'calendar-read',
    'source_type': 'mcp',
    'name_pattern': 'calendar_list',
    'excerpt_chars': 1200,
    'lease_ttl_seconds': 60,
}


def canary_settings(allocation=10_000, rolling=200_000, profiles=None):
    quota = {
        'id': 'groq-test',
        'provider': 'groq',
        'model_pattern': 'llama-*',
        'rolling_tpm': rolling,
        'max_input_tokens': 8000,
        'reserved_output_tokens': 600,
        'window_seconds': 60,
    }
    readonly = {
        'policy_version': 'test-readonly-v1',
        'allocation_basis_points': allocation,
        'channels': ['dashboard'],
        'provider_kinds': ['api'],
        'min_resolver_score': 0.40,
        'capability_profiles': [dict(DEFAULT_PROFILE)] if profiles is None else profiles,
    }
    return {
        'context_runtime': {
            'mode': 'canary',
            'canary': {'quota_profiles': [quota]},
            'readonly_canary': readonly,
        }
    }


def calendar_schema(field='date'):
    return {
        'type': 'object',
        'properties': {field: {'type': 'string'}},
        'required': [field],
        'additionalProperties': False,
    }


def calendar_tool(schema=None):
    return {
        'fn': 'calendar_list',
        'name': 'calendar_list',
        'server': 'calendar',
        'description': CALENDAR_ASK,
        'schema': schema or calendar_schema(),
    }


def calendar_route(call, effect='read', mode='readonly', **extra):
    route = {
        'source_type': 'mcp',
        'source_id': 'calendar',
        'effect': effect,
        'required_mode': mode,
        'health': 'healthy',
        'call': call,
    }
    route.update(extra)
    return {'calendar_list': route}


def encrypted_store(runtime, state_dir):
    key = Fernet(Fernet.generate_key())
    return EvidenceStore(
        runtime,
        state_dir,
        encryptor=lambda plain: 'enc:' + key.encrypt(plain.encode()).decode(),
        decryptor=lambda sealed: key.decrypt(sealed[4:].encode()).decode(),
        ready_check=lambda: True,
    )


def build_stack(tmp_path, settings=None, tools=None, routes=None, discoverer=None):
    """Wire registry, runtime, evidence store, executor and canary around one calendar tool."""
    settings = settings or canary_settings()
    brain = tmp_path / 'brain'
    tools = list(tools or [calendar_tool()])
    tool_calls = []

    async def read_calendar(args):
        tool_calls.append(dict(args))
        return {'date': args.get('date'), 'events': ['review at 09:00']}

    routes = routes or calendar_route(read_calendar)
    registry = CapabilityRegistry(tmp_path / 'registry')
    registry.refresh_tools(brain, tools, routes)
    runtime = ObserveRuntime(tmp_path / 'runtime', settings_reader=lambda: settings)
    trace = runtime.start_turn('session-phase6', str(brain), 'dashboard')
    trace.registry_revision = registry.revision(brain)
    store = encrypted_store(runtime, tmp_path / 'runtime')
    executor = CapabilityExecutor(registry, runtime, store)

    async def same_tools(mode, root):
        return tools, routes

    canary = ReadonlyPathCanary(
        registry,
        DeterministicResolver(registry),
        ContextCompiler(registry),
        runtime,
        executor,
        lambda: settings,
        discoverer or same_tools,
    )
    return SimpleNamespace(
        brain=brain,
        registry=registry,
        runtime=runtime,
        trace=trace,
        store=store,
        executor=executor,
        canary=canary,
        calls=tool_calls,
    )


def prepare(stack, trace=None, objective=CALENDAR_ASK, actor='actor-1'):
    request = (
        trace or stack.trace,
        objective,
        str(stack.brain),
        'dashboard',
        'groq',
        'llama-3.3',
        'api',
        actor,
    )
    return asyncio.run(stack.canary.prepare(*request))


def runtime_db(tmp_path):
    return sqlite3.connect(tmp_path / 'runtime' / 'runtime.db')


def test_admission_offers_one_exact_schema_and_holds_two_rounds(tmp_path):
    stack = build_stack(tmp_path)
    plan = prepare(stack)
    assert plan.action == 'execute' and plan.execution_path == 'readonly'
    assert plan.tool_spec['function']['name'] == 'calendar_list'
    assert plan.tool_spec['function']['parameters'] == calendar_tool()['schema']
    assert plan.lease.allowed_effect == 'read'
    assert plan.lease.schema_hash == stack.registry.schema_hash(calendar_tool()['schema'])
    assert plan.reserved_output_tokens == 1200
    assert plan.reservation_id.startswith('qa_')
    assert plan.estimated_input_tokens < 4000
    assert not stack.calls
    assert stack.runtime.get_task(stack.trace.task_id)['execution_path'] == 'readonly'


def test_quota_exhausted_rejects_before_model_tool_or_lease(tmp_path):
    stack = build_stack(tmp_path, canary_settings(rolling=100))
    plan = prepare(stack)
    assert plan.action == 'reject' and not plan.messages and plan.lease is None
    assert not stack.calls
    lease_rows = runtime_db(tmp_path).execute('SELECT COUNT(*) FROM runtime_capability_leases')
    assert lease_rows.fetchone()[0] == 0


def test_history_reference_or_write_wish_falls_back_to_legacy(tmp_path):
    objectives = ('calendar list like last time', 'delete calendar event today')
    for index, objective in enumerate(objectives):
        plan = prepare(build_stack(tmp_path / str(index)), objective=objective)
        assert plan.action == 'legacy' and plan.lease is None


def test_bad_arguments_single_use_lease_and_sealed_evidence(tmp_path):
    stack = build_stack(tmp_path)
    plan = prepare(stack)
    rejected = asyncio.run(
        stack.executor.invoke(
            stack.trace, 'actor-1', plan.lease, {'unexpected': True}, plan.route_call
        )
    )
    assert rejected.status == 'FAILED_VALIDATION' and not stack.calls
    assert stack.runtime.get_capability_lease(plan.lease.lease_id)['status'] == 'REVOKED'

    # A fresh turn gets a fresh lease for the valid call.
    second_trace = stack.runtime.start_turn('session-phase6-b', str(stack.brain), 'dashboard')
    second_trace.registry_revision = stack.registry.revision(stack.brain)
    second_plan = prepare(stack, trace=second_trace, actor='actor-2')

    async def leaks_a_key(args):
        stack.calls.append(dict(args))
        return {'events': ['review'], 'api_key': 'sk_secret_should_never_persist'}

    def invoke(date):
        return asyncio.run(
            stack.executor.invoke(
                second_trace, 'actor-2', second_plan.lease, {'date': date}, leaks_a_key
            )
        )

    result = invoke('2026-08-01')
    assert result.status == 'SUCCEEDED'
    assert result.evidence.ref.startswith('evidence://task/')
    assert json.loads(stack.store.read_artifact(result.evidence.id))['api_key'] == '[REDACTED]'
    db_bytes = (tmp_path / 'runtime' / 'runtime.db').read_bytes()
    artifact_bytes = (tmp_path / 'runtime' / result.evidence.artifact_path).read_bytes()
    assert b'sk_secret_should_never_persist' not in db_bytes + artifact_bytes
    assert invoke('2026-08-02').status == 'REJECTED'


def test_timeout_records_the_invocation_and_leaves_the_task_running(tmp_path):
    slow_profile = {
        'id': 'calendar-read',
        'source_type': 'mcp',
        'name_pattern': 'calendar_list',
        'timeout_seconds': 1,
        'lease_ttl_seconds': 60,
    }
    stack = build_stack(tmp_path, canary_settings(profiles=[slow_profile]))
    plan = prepare(stack)

    async def never_answers(args):
        await asyncio.sleep(2)

    result = asyncio.run(
        stack.executor.invoke(
            stack.trace, 'actor-1', plan.lease, {'date': '2026-08-01'}, never_answers
        )
    )
    assert result.status == 'TIMEOUT'
    status_row = runtime_db(tmp_path).execute('SELECT status FROM runtime_invocations')
    assert status_row.fetchone()[0] == 'TIMEOUT'
    assert stack.runtime.get_task(stack.trace.task_id)['status'] == 'RUNNING'


def test_changed_schema_is_reloaded_and_resolved_again_before_calling(tmp_path):
    stale_tool = calendar_tool()
    current_tool = calendar_tool(calendar_schema('day'))
    live_calls = []

    async def live_call(args):
        live_calls.append(args)
        return {'ok': True}

    current_routes = calendar_route(live_call)

    async def discover(mode, root):
        return [current_tool], current_routes

    stack = build_stack(tmp_path, tools=[stale_tool], discoverer=discover)
    plan = prepare(stack)
    assert plan.action == 'execute'
    assert plan.tool_spec['function']['parameters'] == current_tool['schema']
    assert plan.lease.schema_hash == stack.registry.schema_hash(current_tool['schema'])
    assert not live_calls
    events = stack.runtime.list_events(stack.trace.task_id)
    assert any(event['event_type'] == 'registry.rebased' for event in events)


def test_write_tools_and_open_multiplexers_never_receive_a_lease(tmp_path):
    def ignore(args):
        return None

    writer_routes = calendar_route(ignore, effect='write', mode='safe')
    writer = build_stack(tmp_path / 'write', tools=[calendar_tool()], routes=writer_routes)
    plan = prepare(writer, actor='actor')
    assert plan.action != 'execute' and plan.lease is None

    multiplex_routes = calendar_route(ignore, multiplexed=True)
    multiplexer = build_stack(tmp_path / 'multi', routes=multiplex_routes)
    plan = prepare(multiplexer, actor='actor')
    assert plan.action == 'reject' and plan.reason == 'lease_issue_failed'


def fake_http_client(body, captured):
    """An httpx.AsyncClient stand-in that records the JSON payload and answers with `body`."""

    class Reply:
        status_code = 200

        def json(self):
            return body

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            captured['payload'] = json
            return Reply()

    return Client


def calendar_spec():
    return {
        'type': 'function',
        'function': {
            'name': 'calendar_list',
            'description': 'read calendar',
            'parameters': calendar_tool()['schema'],
        },
    }


def test_openai_style_planner_pins_the_exact_contract(monkeypatch):
    import engine

    captured = {}
    tool_call = {
        'id': 'one',
        'function': {'name': 'calendar_list', 'arguments': '{"date":"2026-08-01"}'},
    }
    body = {
        'model': 'llama-test',
        'usage': {'prompt_tokens': 10, 'completion_tokens': 4},
        'choices': [{'message': {'tool_calls': [tool_call]}}],
    }
    monkeypatch.setattr(engine.httpx, 'AsyncClient', fake_http_client(body, captured))
    spec = calendar_spec()
    messages = [{'role': 'user', 'content': 'today'}]
    result = asyncio.run(
        engine.single_tool_plan('groq', 'secret', 'llama-test', messages, 'off', spec)
    )
    payload = captured['payload']
    assert result['status'] == 'ok' and result['arguments']['date'] == '2026-08-01'
    assert payload['tools'] == [spec]
    assert payload['parallel_tool_calls'] is False
    assert payload['tool_choice']['function']['name'] == 'calendar_list'


def test_anthropic_planner_sends_its_native_single_tool_contract(monkeypatch):
    import engine

    captured = {}
    tool_use = {
        'type': 'tool_use',
        'id': 'one',
        'name': 'calendar_list',
        'input': {'date': '2026-08-01'},
    }
    body = {
        'model': 'claude-test',
        'usage': {'input_tokens': 8, 'output_tokens': 3},
        'content': [tool_use],
    }
    monkeypatch.setattr(engine.httpx, 'AsyncClient', fake_http_client(body, captured))
    messages = [{'role': 'system', 'content': 'core'}, {'role': 'user', 'content': 'today'}]
    result = asyncio.run(
        engine.single_tool_plan(
            'anthropic-api', 'secret', 'claude-test', messages, 'off', calendar_spec()
        )
    )
    payload = captured['payload']
    assert result['status'] == 'ok'
    assert payload['tools'][0]['input_schema'] == calendar_tool()['schema']
    assert payload['tool_choice'] == {
        'type': 'tool',
        'name': 'calendar_list',
        'disable_parallel_tool_use': True,
    }


class RecordingSocket:
    def __init__(self):
        self.events = []

    async def send_text(self, raw):
        self.events.append(json.loads(raw))


def test_main_loop_makes_two_model_rounds_one_tool_call_and_cites_evidence(tmp_path, monkeypatch):
    import main

    stack = build_stack(tmp_path)
    plan = prepare(stack)
    planner_args = []
    answer_args = []

    async def fake_plan(*args):
        planner_args.append(args)
        return {
            'status': 'ok',
            'arguments': {'date': '2026-08-01'},
            'model': 'llama-3.3',
            'input': 100,
            'output': 10,
        }

    async def answer_events():
        yield {'type': 'meta', 'model': 'llama-3.3'}
        yield {'type': 'usage', 'input': 120, 'output': 30}
        yield {'type': 'text', 'content': 'Anh có một lịch review lúc 09:00.'}

    def fake_stream(*args):
        answer_args.append(args)
        return answer_events()

    replacements = {
        '_api_stream': fake_stream,
        '_CAPABILITY_EXECUTOR': stack.executor,
        '_CONTEXT_COMPILER': stack.canary.compiler,
        '_CONTEXT_RUNTIME': stack.runtime,
        '_QUALITY_GATE': DeterministicQualityGate(),
    }
    monkeypatch.setattr(main.engine, 'single_tool_plan', fake_plan)
    for name, value in replacements.items():
        monkeypatch.setattr(main, name, value)
    monkeypatch.setattr(main.usage_store, 'record', lambda *args, **kwargs: None)
    socket = RecordingSocket()
    text, _ = asyncio.run(
        main._execute_readonly_path(
            plan,
            'groq',
            'secret',
            'llama-3.3',
            'off',
            socket,
            'sid',
            stack.trace,
            CALENDAR_ASK,
            'actor-1',
        )
    )
    assert len(planner_args) == 1 and len(answer_args) == 1 and len(stack.calls) == 1
    assert 'evidence://' in text
    assert [event['type'] for event in socket.events].count('tool_call') == 1
    finished = [
        event
        for event in stack.runtime.list_events(stack.trace.task_id)
        if event['event_type'] == 'readonly_path.completed'
    ]
    assert finished and finished[0]['payload']['model_rounds'] == 2
    body = inspect.getsource(main._execute_readonly_path)
    assert '_api_stream_mcp' not in body and 'compaction.' not in body


def test_shipped_defaults_and_schema_migration_change_nothing(tmp_path):
    import config

    runtime_defaults = config._DEFAULT['context_runtime']
    assert runtime_defaults['mode'] == 'shadow'
    readonly = runtime_defaults['readonly_canary']
    assert readonly['allocation_basis_points'] == 0
    assert readonly['capability_profiles'] == []

    runtime = ObserveRuntime(tmp_path, settings_reader=lambda: canary_settings())
    runtime._conn()
    db = sqlite3.connect(tmp_path / 'runtime.db')
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {'runtime_capability_leases', 'runtime_invocations', 'runtime_evidence'} <= tables


def test_quality_gate_wants_provenance_and_catches_invented_actions():
    gate = DeterministicQualityGate()
    evidence_ref = 'evidence://task/t/step/s/ev_x'

    def reasons(answer):
        return gate.evaluate(
            'x', answer, 'dashboard', expected_evidence_ref=evidence_ref, read_only=True
        ).reasons

    assert 'evidence_ref_missing' in reasons('Có một sự kiện.')
    assert 'false_action_claim' in reasons(f'Đã gửi email. {evidence_ref}')


if __name__ == '__main__':
    # CI runs every test file as a plain script and never calls pytest itself. Without this
    # block the module would only define functions and exit 0: green, yet no assertion ran.
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
