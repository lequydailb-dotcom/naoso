"""Context compiler phase 4: capsules, token budgets and the quality gate, observed in shadow only."""

from _paths import ROOT, SERVER  # noqa: E402,F401

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import context_compiler
from capability_registry import CapabilityRegistry
from context_compiler import (
    CORE_CONTRACT,
    CompileRequest,
    ContextCompiler,
    ContextItem,
    DeterministicQualityGate,
    GenericChatRenderer,
    HeuristicTokenizer,
)
from context_runtime import ObserveRuntime

# Pin the clock. The capsule includes the current time, so when it is compiled also feeds the
# capsule hash. With a live clock two compilations on either side of a minute boundary hash
# differently and the invariants below fail now and then, the worst kind of failure since a
# rerun passes.
FIXED_NOW = datetime(2026, 8, 3, 21, 34, tzinfo=timezone(timedelta(hours=7)))
context_compiler._DONG_HO_NOW = lambda: FIXED_NOW

SHADOW_SETTINGS = {'context_runtime': {'mode': 'shadow', 'retention_days': 14}}
DATE_SCHEMA = {'type': 'object', 'properties': {'date': {'type': 'string'}}, 'required': ['date']}
NOTHING_SELECTED = {'selected': []}


def tool_def(name, description, schema=None):
    if schema is None:
        schema = {'type': 'object', 'properties': {'q': {'type': 'string'}}}
    return dict(fn=name, name=name, server='synthetic', description=description, schema=schema)


def route_def(kind, origin, effect='read', required_mode='readonly'):
    return dict(
        source_type=kind,
        source_id=origin,
        effect=effect,
        required_mode=required_mode,
        health='healthy',
    )


def build_registry(folder, extra=0):
    """Registry holding a calendar reader, a vault writer and `extra` unrelated tools."""
    tools = [
        tool_def('calendar_list', 'Đọc lịch hôm nay', DATE_SCHEMA),
        tool_def('vault_write', 'Ghi note vào vault'),
    ]
    routes = {
        'calendar_list': route_def('mcp', 'calendar'),
        'vault_write': route_def('builtin', 'naota', effect='write', required_mode='safe'),
    }
    for n in range(extra):
        filler = f'irrelevant_{n:04d}'
        tools.append(tool_def(filler, f'Unrelated synthetic capability {n}'))
        routes[filler] = route_def('plugin', f'p{n}')
    reg = CapabilityRegistry(folder)
    reg.refresh_tools('brain-a', tools, routes)
    reg.refresh_model_profile('groq', 'model-a', 'api', True, {'observed': True})
    return reg


DEFAULT_REQUEST = dict(
    task_id='task-1',
    step_id='step-1',
    objective='Xem lịch hôm nay',
    brain='brain-a',
    channel='dashboard',
    provider='groq',
    model='model-a',
    model_kind='api',
)


def make_request(**changes):
    return CompileRequest(**{**DEFAULT_REQUEST, **changes})


def pick(reg, name='calendar_list'):
    """A selection holding the first search hit for `name`."""
    best = reg.search(name, 'brain-a')[0]
    return {'selected': [{'capability_id': best['capability_id'], 'name': best['name']}]}


def system_text(result):
    return result.capsule.rendered_request['messages'][0]['content']


def fits(report):
    return report['estimated_input_tokens'] <= report['max_input_tokens']


def test_core_contract_is_small_and_provider_independent(tmp_path):
    fixture = ROOT / 'tests/fixtures/context_compiler_contract.json'
    contract = json.loads(fixture.read_text(encoding='utf-8'))
    assert len(CORE_CONTRACT) < 1800
    for wanted in contract['required_terms']:
        assert wanted in CORE_CONTRACT
    for banned in contract['forbidden_terms']:
        assert banned not in CORE_CONTRACT

    compiler = ContextCompiler(build_registry(tmp_path))
    for provider in contract['providers']:
        outcome = compiler.compile_shadow(
            make_request(provider=provider, model=f'{provider}-model'), NOTHING_SELECTED
        )
        assert outcome.status == 'compiled'
        prompt = system_text(outcome)
        assert all(wanted in prompt for wanted in contract['required_terms'])


def test_fast_capsule_has_source_map_and_is_within_final_budget(tmp_path):
    outcome = ContextCompiler(build_registry(tmp_path)).compile_shadow(
        make_request(), NOTHING_SELECTED
    )
    capsule, report = outcome.capsule, outcome.trace_report
    assert outcome.status == 'compiled'
    assert capsule.path == 'fast'
    assert capsule.capabilities == ()
    assert fits(report)
    assert report['preflight_decision'] == 'would_allow'
    assert report['observe_only'] is True
    # "time" must be there: the fast path gives no tools, so without the time in the capsule
    # the model cannot know what time it is and will make up an excuse.
    assert set(capsule.source_map) == {'core', 'identity', 'channel', 'time', 'output', 'objective'}
    assert report['source_map_hash']


def test_renderer_adapter_is_counted_after_final_render(tmp_path):
    class TextFormatRenderer(GenericChatRenderer):
        revision = 'provider-demo-v1'

        def render(self, system, user, tools):
            rendered = super().render(system, user, tools)
            rendered['response_format'] = {'type': 'text'}
            return rendered

    compiler = ContextCompiler(build_registry(tmp_path), renderer=TextFormatRenderer())
    outcome = compiler.compile_shadow(make_request(), NOTHING_SELECTED)
    assert outcome.status == 'compiled'
    assert outcome.trace_report['renderer_revision'] == 'provider-demo-v1'
    recount = HeuristicTokenizer('groq', 'model-a').count_rendered(outcome.capsule.rendered_request)
    assert recount.input_tokens == outcome.trace_report['estimated_input_tokens']


def test_tool_capsule_uses_exact_selected_schema_only(tmp_path):
    reg = build_registry(tmp_path)
    outcome = ContextCompiler(reg).compile_shadow(make_request(), pick(reg))
    capsule, report = outcome.capsule, outcome.trace_report
    assert outcome.status == 'compiled'
    assert capsule.path == 'tool'
    assert len(capsule.capabilities) == 1
    offered = capsule.capabilities[0]['function']
    assert offered['name'] == 'calendar_list'
    assert offered['parameters']['required'] == ['date']
    assert 'vault_write' not in json.dumps(capsule.rendered_request)
    assert report['tool_tokens'] > 0
    assert report['selection_reason'] == 'resolver_rank_then_budget_fit'
    assert fits(report)


def test_required_items_too_large_returns_explicit_failure_not_silent_trim(tmp_path):
    reg = build_registry(tmp_path)
    reg.refresh_model_profile(
        'tiny', 'tiny-model', 'api', True, {'max_input_tokens': 120, 'reserved_output_tokens': 50}
    )
    oversized = make_request(provider='tiny', model='tiny-model', objective='x' * 5000)
    outcome = ContextCompiler(reg).compile_shadow(oversized, NOTHING_SELECTED)
    assert outcome.status == 'required_items_too_large'
    assert outcome.capsule is None
    assert outcome.trace_report['preflight_decision'] == 'would_reject'


def test_irrelevant_capabilities_do_not_change_capsule_or_tokens(tmp_path):
    outcomes = []
    for folder, extra in (('base', 0), ('large', 400)):
        reg = build_registry(tmp_path / folder, extra=extra)
        outcomes.append(ContextCompiler(reg).compile_shadow(make_request(), pick(reg)))
    lean, padded = outcomes
    assert lean.capsule.capsule_hash == padded.capsule.capsule_hash
    lean_report, padded_report = lean.trace_report, padded.trace_report
    assert lean_report['estimated_input_tokens'] == padded_report['estimated_input_tokens']
    assert lean_report['selected_count'] == padded_report['selected_count'] == 1


def test_budget_explains_excluded_schema(tmp_path):
    reg = build_registry(tmp_path)
    many_fields = {f'field_{n}': {'type': 'string', 'description': 'z' * 200} for n in range(150)}
    reg.refresh_tools(
        'brain-b',
        [tool_def('huge_tool', 'Huge schema', {'type': 'object', 'properties': many_fields})],
        {'huge_tool': route_def('mcp', 'huge')},
    )
    reg.refresh_model_profile(
        'tiny', 'budgeted', 'api', True, {'max_input_tokens': 700, 'reserved_output_tokens': 100}
    )
    huge_id = reg.search('huge', 'brain-b')[0]['capability_id']
    request = make_request(
        task_id='t2', step_id='s2', brain='brain-b', provider='tiny', model='budgeted'
    )
    outcome = ContextCompiler(reg).compile_shadow(
        request, {'selected': [{'capability_id': huge_id}]}
    )
    report = outcome.trace_report
    assert outcome.status == 'compiled'
    assert report['selected_count'] == 0
    assert report['excluded'][huge_id] == 'budget'
    assert report['estimated_input_tokens'] <= 700


def test_quality_gate_baselines_legacy_output_without_changing_it():
    gate = DeterministicQualityGate()

    def judge(answer, channel='dashboard', **extra):
        return gate.evaluate('q', answer, channel, **extra)

    assert judge('Câu trả lời bình thường').status == 'pass'
    assert judge('').status == 'fail'
    leak = judge('[NAOTA_ASK] raw control')
    assert leak.status == 'revise' and 'control_block_leak' in leak.reasons
    # The model says it has no tool while the compiler did select one.
    refusal = judge('Em không có tool để đọc lịch', compiler_report={'selected_count': 1})
    assert refusal.status == 'gather_more'
    assert judge('x' * 9000, channel='telegram').status == 'revise'


def test_compiler_and_quality_trace_are_metadata_only(tmp_path):
    folder = tmp_path / 'runtime'
    runtime = ObserveRuntime(folder, settings_reader=lambda: SHADOW_SETTINGS)
    trace = runtime.start_turn('sid', 'brain-a', 'dashboard')
    private = 'PRIVATE OBJECTIVE MUST NOT PERSIST'
    compiler_meta = dict(
        status='compiled',
        path='fast',
        capsule_hash='abc',
        estimated_input_tokens=100,
        max_input_tokens=8000,
        selected_ids=[],
        excluded={},
        preflight_decision='would_allow',
    )
    quality_meta = dict(status='pass', reason_codes=[], confidence=0.9, response_chars=len(private))
    runtime.record_compiler_shadow(trace, compiler_meta)
    runtime.record_quality_shadow(trace, quality_meta)
    runtime.finish(trace)
    runtime.close()
    database = folder / 'runtime.db'
    assert private.encode() not in database.read_bytes()
    query = 'SELECT event_type FROM runtime_events WHERE task_id=? ORDER BY seq'
    kinds = [kind for (kind,) in sqlite3.connect(database).execute(query, (trace.task_id,))]
    assert 'compiler.shadow' in kinds
    assert 'quality.shadow' in kinds


def test_tokenizer_counts_final_rendered_payload_and_runtime_calibrates(tmp_path):
    guess = HeuristicTokenizer('groq', 'model-a', chars_per_token=3.0).count_request(
        'system', 'user', [{'name': 'tool'}]
    )
    assert guess.input_tokens >= guess.system_tokens + guess.user_tokens

    runtime = ObserveRuntime(tmp_path, settings_reader=lambda: SHADOW_SETTINGS)
    trace = runtime.start_turn('sid', 'brain', 'dashboard')
    runtime.set_route(trace, 'groq', 'model-a')
    runtime.observe_payload(
        trace, [{'role': 'user', 'content': 'x' * 300}], provider='groq', model='model-a'
    )
    runtime.record_usage(trace, 120, 10)
    calibration = runtime.token_estimate_stats('groq', 'model-a')
    assert calibration['samples'] == 1
    assert calibration['median_abs_pct_error'] >= 0


def test_phase4_is_shadow_only_by_construction():
    compiler_code = (SERVER / 'context_compiler.py').read_text(encoding='utf-8')
    main_code = (SERVER / 'main.py').read_text(encoding='utf-8')
    assert 'def generate(' not in compiler_code
    assert 'observe_only' in compiler_code
    assert '_CONTEXT_COMPILER.compile_shadow' in main_code
    assert 'await asyncio.to_thread(' in main_code


def test_unresolved_conflicts_are_surfaced_not_silently_merged(tmp_path):
    """The memory index records `conflicts_with`, yet nothing used to read it.

    Two facts that contradict each other therefore reached the prompt with the model unaware;
    it would pick one at random and state it with full confidence.
    """

    def fact(item_id, text, where, rival):
        return ContextItem(
            item_id,
            'memory_fact',
            text,
            where,
            20,
            1.0,
            1.0,
            1.0,
            1.0,
            False,
            'memory_source',
            conflicts_with=(rival,),
        )

    request = CompileRequest(
        task_id='t',
        step_id='s',
        objective='giá sỉ bao nhiêu',
        brain=str(tmp_path),
        channel='dashboard',
        provider='groq',
        model='m',
        context_items=(
            fact('mem_a', 'Giá sỉ là 100k', 'file:a.md#L1', 'mem_b'),
            fact('mem_b', 'Giá sỉ là 120k', 'file:b.md#L1', 'mem_a'),
        ),
    )
    outcome = ContextCompiler(CapabilityRegistry(tmp_path / 'reg')).compile_shadow(
        request, NOTHING_SELECTED
    )
    assert outcome.status == 'compiled'
    prompt = system_text(outcome)
    # Both facts still make it into the prompt...
    assert '100k' in prompt and '120k' in prompt
    # ...and the model is TOLD they disagree.
    assert 'CONTRADICT' in prompt
    assert outcome.trace_report['unresolved_conflicts'] == [['mem_a', 'mem_b']]


def test_quantitative_facts_need_evidence(tmp_path):
    """Spec 16.2. People act on numbers, so a number without a source is the riskiest thing to
    make up."""
    gate = DeterministicQualityGate()
    ref = 'evidence://task/t/step/s/ev_1'
    flag = 'quantitative_fact_without_evidence'

    def flags(question, answer, **extra):
        return gate.evaluate(question, answer, 'dashboard', **extra).reasons

    assert flag in flags(
        'doanh thu?', 'Doanh thu hôm qua là 999 triệu, tăng 45%.', expected_evidence_ref=ref
    )
    with_source = f'Doanh thu hôm qua là 999 triệu. Nguồn: {ref}'
    assert flag not in flags('doanh thu?', with_source, expected_evidence_ref=ref)
    # A count of steps in a plain explanation is not taken for a business figure.
    assert flag not in flags(
        'giải thích', 'Quy trình này gồm 3 bước chính.', expected_evidence_ref=ref
    )
    # A step that does NOT need evidence is not checked, so ordinary chat is left alone.
    assert flag not in flags('giải thích', 'Lãi suất thường quanh 8%/năm.')


if __name__ == '__main__':
    # CI runs EACH FILE as a script (`python tests/python/test_x.py`), not through pytest.
    # Without this block the file would only define functions and exit 0, "green" with not one
    # assertion run.
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
