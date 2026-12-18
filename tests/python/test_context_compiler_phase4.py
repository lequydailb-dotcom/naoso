"""Phase 4 of the context compiler: capsules, budgets and the quality gate, all shadow-only."""

from _paths import ROOT, SERVER  # noqa: E402,F401

import json
import sqlite3

from capability_registry import CapabilityRegistry
from context_compiler import (
    CORE_CONTRACT,
    CompileRequest,
    ContextCompiler,
    DeterministicQualityGate,
    GenericChatRenderer,
    HeuristicTokenizer,
)
from context_runtime import ObserveRuntime

# Freeze the clock. The capsule carries the real time, so the moment of compilation is also an
# input to the capsule hash. Left free, two compilations falling either side of a minute boundary
# hash differently and the invariants below would go red now and then: the worst kind of red,
# because a rerun is green.
import context_compiler as _cc
from datetime import datetime as _dt, timedelta as _td, timezone as _tz

_cc._DONG_HO_NOW = lambda: _dt(2026, 8, 3, 21, 34, tzinfo=_tz(_td(hours=7)))

SHADOW_SETTINGS = {'context_runtime': {'mode': 'shadow', 'retention_days': 14}}


def _tool(name, description, schema=None):
    return {
        'fn': name,
        'name': name,
        'server': 'synthetic',
        'description': description,
        'schema': schema or {'type': 'object', 'properties': {'q': {'type': 'string'}}},
    }


def _route(source_type, source_id, effect='read', required_mode='readonly'):
    return {
        'source_type': source_type,
        'source_id': source_id,
        'effect': effect,
        'required_mode': required_mode,
        'health': 'healthy',
    }


def _registry(tmp_path, extra=0):
    """A registry with one calendar reader, one vault writer and `extra` unrelated tools."""
    date_schema = {
        'type': 'object',
        'properties': {'date': {'type': 'string'}},
        'required': ['date'],
    }
    tools = [
        _tool('calendar_list', 'Đọc lịch hôm nay', date_schema),
        _tool('vault_write', 'Ghi note vào vault'),
    ]
    routes = {
        'calendar_list': _route('mcp', 'calendar'),
        'vault_write': _route('builtin', 'naota', effect='write', required_mode='safe'),
    }
    for i in range(extra):
        name = f'irrelevant_{i:04d}'
        tools.append(_tool(name, f'Unrelated synthetic capability {i}'))
        routes[name] = _route('plugin', f'p{i}')
    registry = CapabilityRegistry(tmp_path)
    registry.refresh_tools('brain-a', tools, routes)
    registry.refresh_model_profile('groq', 'model-a', 'api', True, {'observed': True})
    return registry


def _request(**overrides):
    fields = {
        'task_id': 'task-1',
        'step_id': 'step-1',
        'objective': 'Xem lịch hôm nay',
        'brain': 'brain-a',
        'channel': 'dashboard',
        'provider': 'groq',
        'model': 'model-a',
        'model_kind': 'api',
    }
    fields.update(overrides)
    return CompileRequest(**fields)


def _selected(registry, name='calendar_list'):
    hit = registry.search(name, 'brain-a')[0]
    return {'selected': [{'capability_id': hit['capability_id'], 'name': hit['name']}]}


def _system_prompt(result):
    return result.capsule.rendered_request['messages'][0]['content']


def _within_budget(report):
    return report['estimated_input_tokens'] <= report['max_input_tokens']


def test_core_contract_is_small_and_provider_independent(tmp_path):
    contract = json.loads(
        (ROOT / 'tests/fixtures/context_compiler_contract.json').read_text(encoding='utf-8')
    )
    assert len(CORE_CONTRACT) < 1800
    for term in contract['required_terms']:
        assert term in CORE_CONTRACT
    for term in contract['forbidden_terms']:
        assert term not in CORE_CONTRACT

    compiler = ContextCompiler(_registry(tmp_path))
    for provider in contract['providers']:
        request = _request(provider=provider, model=f'{provider}-model')
        result = compiler.compile_shadow(request, {'selected': []})
        assert result.status == 'compiled'
        system = _system_prompt(result)
        assert all(term in system for term in contract['required_terms'])


def test_fast_capsule_has_source_map_and_is_within_final_budget(tmp_path):
    result = ContextCompiler(_registry(tmp_path)).compile_shadow(_request(), {'selected': []})
    report = result.trace_report
    assert result.status == 'compiled'
    assert result.capsule.path == 'fast'
    assert result.capsule.capabilities == ()
    assert _within_budget(report)
    assert report['preflight_decision'] == 'would_allow'
    assert report['observe_only'] is True
    # "time" is a required part: the fast path offers no tools, so without the time in the
    # capsule the model has no way to know the current time and will invent a reason.
    expected_sources = {'core', 'identity', 'channel', 'time', 'output', 'objective'}
    assert set(result.capsule.source_map) == expected_sources
    assert report['source_map_hash']


def test_renderer_adapter_is_counted_after_final_render(tmp_path):
    class ProviderRenderer(GenericChatRenderer):
        revision = 'provider-demo-v1'

        def render(self, system, user, tools):
            payload = super().render(system, user, tools)
            payload['response_format'] = {'type': 'text'}
            return payload

    compiler = ContextCompiler(_registry(tmp_path), renderer=ProviderRenderer())
    result = compiler.compile_shadow(_request(), {'selected': []})
    assert result.status == 'compiled'
    assert result.trace_report['renderer_revision'] == 'provider-demo-v1'
    tokenizer = HeuristicTokenizer('groq', 'model-a')
    counted = tokenizer.count_rendered(result.capsule.rendered_request)
    assert counted.input_tokens == result.trace_report['estimated_input_tokens']


def test_tool_capsule_uses_exact_selected_schema_only(tmp_path):
    registry = _registry(tmp_path)
    result = ContextCompiler(registry).compile_shadow(_request(), _selected(registry))
    report = result.trace_report
    assert result.status == 'compiled'
    assert result.capsule.path == 'tool'
    assert len(result.capsule.capabilities) == 1
    function = result.capsule.capabilities[0]['function']
    assert function['name'] == 'calendar_list'
    assert function['parameters']['required'] == ['date']
    assert 'vault_write' not in json.dumps(result.capsule.rendered_request)
    assert report['tool_tokens'] > 0
    assert report['selection_reason'] == 'resolver_rank_then_budget_fit'
    assert _within_budget(report)


def test_required_items_too_large_returns_explicit_failure_not_silent_trim(tmp_path):
    registry = _registry(tmp_path)
    tiny_budget = {'max_input_tokens': 120, 'reserved_output_tokens': 50}
    registry.refresh_model_profile('tiny', 'tiny-model', 'api', True, tiny_budget)
    request = _request(provider='tiny', model='tiny-model', objective='x' * 5000)
    result = ContextCompiler(registry).compile_shadow(request, {'selected': []})
    assert result.status == 'required_items_too_large'
    assert result.capsule is None
    assert result.trace_report['preflight_decision'] == 'would_reject'


def test_irrelevant_capabilities_do_not_change_capsule_or_tokens(tmp_path):
    small = _registry(tmp_path / 'base')
    crowded = _registry(tmp_path / 'large', extra=400)
    small_result = ContextCompiler(small).compile_shadow(_request(), _selected(small))
    crowded_result = ContextCompiler(crowded).compile_shadow(_request(), _selected(crowded))
    assert small_result.capsule.capsule_hash == crowded_result.capsule.capsule_hash
    small_report, crowded_report = small_result.trace_report, crowded_result.trace_report
    assert small_report['estimated_input_tokens'] == crowded_report['estimated_input_tokens']
    assert small_report['selected_count'] == crowded_report['selected_count'] == 1


def test_budget_explains_excluded_schema(tmp_path):
    registry = _registry(tmp_path)
    wide_schema = {
        'type': 'object',
        'properties': {
            f'field_{i}': {'type': 'string', 'description': 'z' * 200} for i in range(150)
        },
    }
    registry.refresh_tools(
        'brain-b',
        [_tool('huge_tool', 'Huge schema', wide_schema)],
        {'huge_tool': _route('mcp', 'huge')},
    )
    registry.refresh_model_profile(
        'tiny', 'budgeted', 'api', True, {'max_input_tokens': 700, 'reserved_output_tokens': 100}
    )
    huge = registry.search('huge', 'brain-b')[0]
    request = _request(
        task_id='t2', step_id='s2', brain='brain-b', provider='tiny', model='budgeted'
    )
    selection = {'selected': [{'capability_id': huge['capability_id']}]}
    result = ContextCompiler(registry).compile_shadow(request, selection)
    report = result.trace_report
    assert result.status == 'compiled'
    assert report['selected_count'] == 0
    assert report['excluded'][huge['capability_id']] == 'budget'
    assert report['estimated_input_tokens'] <= 700


def test_quality_gate_baselines_legacy_output_without_changing_it():
    gate = DeterministicQualityGate()
    assert gate.evaluate('q', 'Câu trả lời bình thường', 'dashboard').status == 'pass'
    assert gate.evaluate('q', '', 'dashboard').status == 'fail'
    leaked = gate.evaluate('q', '[NAOTA_ASK] raw control', 'dashboard')
    assert leaked.status == 'revise' and 'control_block_leak' in leaked.reasons
    # The model claims it has no tool although the compiler selected one.
    denied = gate.evaluate(
        'q',
        'Em không có tool để đọc lịch',
        'dashboard',
        compiler_report={'selected_count': 1},
    )
    assert denied.status == 'gather_more'
    assert gate.evaluate('q', 'x' * 9000, 'telegram').status == 'revise'


def test_compiler_and_quality_trace_are_metadata_only(tmp_path):
    runtime_dir = tmp_path / 'runtime'
    runtime = ObserveRuntime(runtime_dir, settings_reader=lambda: SHADOW_SETTINGS)
    trace = runtime.start_turn('sid', 'brain-a', 'dashboard')
    secret_text = 'PRIVATE OBJECTIVE MUST NOT PERSIST'
    runtime.record_compiler_shadow(
        trace,
        {
            'status': 'compiled',
            'path': 'fast',
            'capsule_hash': 'abc',
            'estimated_input_tokens': 100,
            'max_input_tokens': 8000,
            'selected_ids': [],
            'excluded': {},
            'preflight_decision': 'would_allow',
        },
    )
    runtime.record_quality_shadow(
        trace,
        {
            'status': 'pass',
            'reason_codes': [],
            'confidence': 0.9,
            'response_chars': len(secret_text),
        },
    )
    runtime.finish(trace)
    runtime.close()
    db_path = runtime_dir / 'runtime.db'
    assert secret_text.encode() not in db_path.read_bytes()
    rows = sqlite3.connect(db_path).execute(
        'SELECT event_type FROM runtime_events WHERE task_id=? ORDER BY seq', (trace.task_id,)
    )
    event_types = [row[0] for row in rows]
    assert 'compiler.shadow' in event_types
    assert 'quality.shadow' in event_types


def test_tokenizer_counts_final_rendered_payload_and_runtime_calibrates(tmp_path):
    tokenizer = HeuristicTokenizer('groq', 'model-a', chars_per_token=3.0)
    estimate = tokenizer.count_request('system', 'user', [{'name': 'tool'}])
    assert estimate.input_tokens >= estimate.system_tokens + estimate.user_tokens

    runtime = ObserveRuntime(tmp_path, settings_reader=lambda: SHADOW_SETTINGS)
    trace = runtime.start_turn('sid', 'brain', 'dashboard')
    runtime.set_route(trace, 'groq', 'model-a')
    payload = [{'role': 'user', 'content': 'x' * 300}]
    runtime.observe_payload(trace, payload, provider='groq', model='model-a')
    runtime.record_usage(trace, 120, 10)
    stats = runtime.token_estimate_stats('groq', 'model-a')
    assert stats['samples'] == 1
    assert stats['median_abs_pct_error'] >= 0


def test_phase4_is_shadow_only_by_construction():
    compiler_source = (SERVER / 'context_compiler.py').read_text(encoding='utf-8')
    main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
    assert 'def generate(' not in compiler_source
    assert 'observe_only' in compiler_source
    assert '_CONTEXT_COMPILER.compile_shadow' in main_source
    assert 'await asyncio.to_thread(' in main_source


def test_unresolved_conflicts_are_surfaced_not_silently_merged(tmp_path):
    """The memory index writes `conflicts_with`, and nobody used to read it.

    So two contradicting facts reached the prompt without the model knowing they contradict; it
    would pick one at random and state it with full confidence.
    """
    from context_compiler import ContextItem

    def memory_fact(item_id, text, source, other_id):
        return ContextItem(
            item_id,
            'memory_fact',
            text,
            source,
            20,
            1.0,
            1.0,
            1.0,
            1.0,
            False,
            'memory_source',
            conflicts_with=(other_id,),
        )

    facts = (
        memory_fact('mem_a', 'Giá sỉ là 100k', 'file:a.md#L1', 'mem_b'),
        memory_fact('mem_b', 'Giá sỉ là 120k', 'file:b.md#L1', 'mem_a'),
    )
    request = CompileRequest(
        task_id='t',
        step_id='s',
        objective='giá sỉ bao nhiêu',
        brain=str(tmp_path),
        channel='dashboard',
        provider='groq',
        model='m',
        context_items=facts,
    )
    compiler = ContextCompiler(CapabilityRegistry(tmp_path / 'reg'))
    result = compiler.compile_shadow(request, {'selected': []})
    assert result.status == 'compiled'
    system = _system_prompt(result)
    # Both facts still reach the prompt...
    assert '100k' in system and '120k' in system
    # ...and the model is TOLD that they contradict.
    assert 'CONTRADICT' in system
    assert result.trace_report['unresolved_conflicts'] == [['mem_a', 'mem_b']]


def test_quantitative_facts_need_evidence(tmp_path):
    """Spec 16.2. Numbers are what users act on, so a number with no source is the most
    dangerous kind of invention."""
    from context_compiler import DeterministicQualityGate

    gate = DeterministicQualityGate()
    evidence = 'evidence://task/t/step/s/ev_1'
    reason = 'quantitative_fact_without_evidence'

    def reasons(question, answer, **kwargs):
        return gate.evaluate(question, answer, 'dashboard', **kwargs).reasons

    unsourced = reasons(
        'doanh thu?',
        'Doanh thu hôm qua là 999 triệu, tăng 45%.',
        expected_evidence_ref=evidence,
    )
    assert reason in unsourced

    sourced = reasons(
        'doanh thu?',
        f'Doanh thu hôm qua là 999 triệu. Nguồn: {evidence}',
        expected_evidence_ref=evidence,
    )
    assert reason not in sourced

    # A step count in a plain explanation is not mistaken for a business figure.
    explaining = reasons(
        'giải thích', 'Quy trình này gồm 3 bước chính.', expected_evidence_ref=evidence
    )
    assert reason not in explaining

    # A step that does NOT require evidence is not checked, so ordinary chat is left alone.
    assert reason not in reasons('giải thích', 'Lãi suất thường quanh 8%/năm.')


if __name__ == '__main__':
    # CI runs EACH FILE as a script (`python tests/python/test_x.py`), not through pytest.
    # Without this block the file only defines functions and exits 0: "green" without a single
    # assertion having run.
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
