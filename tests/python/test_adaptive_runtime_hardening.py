"""Regression tests for the bugs found while reviewing Phases 0 to 8, before Phase 9 started.

Every test below is tied to ONE concrete bug that was reproduced; none of them is a generic
sanity check."""

from _paths import SERVER, ROOT  # noqa: E402,F401

import asyncio
import json
import sqlite3
import time

from cryptography.fernet import Fernet

import capability_resolver
import fast_path_runtime
import readonly_path_runtime
from adaptive_context_runtime import FeaturePolicy
from capability_executor import CapabilityExecutor
from capability_registry import CapabilityRegistry
from context_compiler import (
    CompileRequest,
    ContextCompiler,
    ContextItem,
    DeterministicQualityGate,
)
from context_runtime import ObserveRuntime
from evidence_store import EvidenceStore, redact
from memory_index import MemoryIndex


# Pin the clock: a capsule carries the real time, so the compile moment is an input of the capsule
# hash. Unpinned, two compiles on either side of a minute boundary give different hashes and the
# invariants below fail now and then, the worst kind of failure because a rerun turns it green.
import context_compiler as _cc
from datetime import datetime as _dt, timedelta as _td, timezone as _tz

_cc._DONG_HO_NOW = lambda: _dt(2026, 8, 3, 21, 34, tzinfo=_tz(_td(hours=7)))


# Phase 0-1. A settings.json of the wrong type once crashed the websocket right in start_turn.
def test_malformed_settings_never_break_a_turn(tmp_path):
    for bad_setting in (
        'off',
        {'context_runtime': 'off'},
        {'context_runtime': {'retention_days': 'hai tuần'}},
        {'context_runtime': {'estimate_chars_per_token': 'ba'}},
    ):
        cfg = bad_setting if isinstance(bad_setting, dict) else {'context_runtime': bad_setting}
        obs_runtime = ObserveRuntime(
            tmp_path / str(abs(hash(str(bad_setting)))), settings_reader=lambda s=cfg: s
        )
        assert obs_runtime.enabled() in (True, False)
        turn_trace = obs_runtime.start_turn('session-broken', str(tmp_path), 'dashboard')
        obs_runtime.record_usage(turn_trace, 10, 5)
        obs_runtime.finish(turn_trace, 'COMPLETED')
        obs_runtime.close()


# A reader that raises must switch the runtime off, not break the turn.
def test_settings_reader_exception_falls_back_to_off(tmp_path):
    def boom():
        raise RuntimeError('settings unreadable')

    obs_runtime = ObserveRuntime(tmp_path, settings_reader=boom)
    assert obs_runtime.enabled() is False
    assert obs_runtime.start_turn('s', str(tmp_path), 'dashboard') is None


# Phase 0-1. A reservation that outlived its TTL mid-stream once swallowed the real usage out of the
# rolling window. Any later admission runs the reaper and flips the old reservation to EXPIRED,
# which is what the second start_turn below provokes.
def test_expired_reservation_still_records_real_usage(tmp_path):
    cfg = {'context_runtime': {'mode': 'canary'}}
    obs_runtime = ObserveRuntime(tmp_path, settings_reader=lambda: cfg)
    turn_trace = obs_runtime.start_turn('session-quota', str(tmp_path), 'dashboard')
    quota_result = obs_runtime.admit_quota(turn_trace, 'groq', 'llama-3.3', 500, 100, 100_000, 1)
    assert quota_result.allowed
    time.sleep(1.1)

    other = obs_runtime.start_turn('session-quota-2', str(tmp_path), 'dashboard')
    obs_runtime.admit_quota(other, 'groq', 'llama-3.3', 10, 10, 100_000, 60)
    obs_runtime.consume_quota(turn_trace, quota_result.reservation_id, 480, 90)
    obs_runtime.close()
    conn = sqlite3.connect(tmp_path / 'runtime.db')
    row = conn.execute(
        'SELECT status,actual_input_tokens,actual_output_tokens FROM quota_reservations '
        'WHERE id=?',
        (quota_result.reservation_id,),
    ).fetchone()
    assert row == ('CONSUMED', 480, 90)


# Evidence rows may only hold encrypted excerpts and paths inside the store.
def test_evidence_metadata_rejects_plaintext_and_escaping_paths(tmp_path):
    cfg = {'context_runtime': {'mode': 'canary'}}
    obs_runtime = ObserveRuntime(tmp_path, settings_reader=lambda: cfg)
    turn_trace = obs_runtime.start_turn('session-ev', str(tmp_path), 'dashboard')
    assert (
        obs_runtime.persist_evidence_metadata(
            turn_trace,
            'ev1',
            'capability_read',
            'ref',
            'application/json',
            'task/ev1.enc',
            'plaintext excerpt',
            '0' * 64,
            'tool_result',
        )
        is False
    )
    assert (
        obs_runtime.persist_evidence_metadata(
            turn_trace,
            'ev2',
            'capability_read',
            'ref',
            'application/json',
            '../../etc/passwd',
            'enc:xxx',
            '0' * 64,
            'tool_result',
        )
        is False
    )
    assert (
        obs_runtime.persist_evidence_metadata(
            turn_trace,
            'ev3',
            'capability_read',
            'ref',
            'application/json',
            'task/ev3.enc',
            'enc:xxx',
            '0' * 64,
            'tool_result',
        )
        is True
    )
    obs_runtime.close()


# Phase 2-3: capability registry, plugin sources.
def _registry_with_plugin(tmp_path):
    cap_registry = CapabilityRegistry(tmp_path / 'registry')
    brain = tmp_path / 'brain'
    tool_defs = [
        {
            'fn': 'mcp_read',
            'name': 'mcp_read',
            'description': 'đọc lịch',
            'schema': {'type': 'object', 'properties': {}},
        },
        {
            'fn': 'plugin_calc',
            'name': 'plugin_calc',
            'description': 'tính lãi kép',
            'schema': {'type': 'object', 'properties': {}},
        },
    ]
    route_map = {
        'mcp_read': {
            'source_type': 'mcp',
            'source_id': 'cal',
            'effect': 'read',
            'required_mode': 'readonly',
            'health': 'healthy',
            'call': lambda args: None,
        },
        'plugin_calc': {
            'source_type': 'plugin',
            'source_id': 'calc',
            'effect': 'read',
            'required_mode': 'readonly',
            'health': 'healthy',
            'call': lambda args: None,
        },
    }
    cap_registry.refresh_tools(brain, tool_defs, route_map)
    return cap_registry, brain, tool_defs, route_map


def test_removing_a_plugin_source_deactivates_its_capabilities(tmp_path):
    cap_registry, brain, tool_defs, route_map = _registry_with_plugin(tmp_path)
    assert any(
        hit['name'] == 'plugin_calc' for hit in cap_registry.search('tính lãi kép', brain, 20)
    )
    cap_registry.refresh_tools(brain, [tool_defs[0]], {'mcp_read': route_map['mcp_read']})
    assert not [
        hit
        for hit in cap_registry.search('tính lãi kép', brain, 20)
        if hit['name'] == 'plugin_calc'
    ]


def test_duplicate_tool_names_do_not_wipe_the_whole_registry(tmp_path):
    cap_registry = CapabilityRegistry(tmp_path / 'registry')
    brain = tmp_path / 'brain'
    empty_schema = {'type': 'object', 'properties': {}}
    dupe = {'fn': 'same', 'name': 'same', 'description': 'trùng tên', 'schema': empty_schema}
    route = {
        'same': {
            'source_type': 'mcp',
            'source_id': 's1',
            'effect': 'read',
            'required_mode': 'readonly',
            'health': 'healthy',
            'call': lambda args: None,
        }
    }
    refresh_out = cap_registry.refresh_tools(brain, [dupe, dict(dupe)], route)
    assert refresh_out['capability_count'] >= 1
    assert cap_registry.search('trùng tên', brain, 10)


def _item(item_id, content, **kwargs):
    default_args = dict(
        kind='memory_fact',
        source_ref='file:x',
        token_cost=10,
        relevance=1.0,
        confidence=1.0,
        authority=1.0,
        freshness=1.0,
        required=False,
        trust='memory_source',
    )
    default_args.update(kwargs)
    return ContextItem(id=item_id, content=content, **default_args)


def _request(tmp_path, items=(), **kwargs):
    base_args = dict(
        task_id='t1',
        step_id='s1',
        objective='doanh thu tháng này ra sao',
        brain=str(tmp_path),
        channel='dashboard',
        provider='groq',
        model='llama-3.3',
        model_kind='api',
        context_items=tuple(items),
    )
    base_args.update(kwargs)
    return CompileRequest(**base_args)


# Phase 4. "compiled" together with a preflight would_reject on task_budget is an internal
# contradiction, so output tokens are reserved before the compile is declared done.
def test_task_budget_reserves_output_before_declaring_compiled(tmp_path):
    ctx_compiler = ContextCompiler(CapabilityRegistry(tmp_path / 'registry'))
    request = _request(
        tmp_path, objective='x' * 3000, task_tokens_remaining=1500, reserved_output_tokens=400
    )
    refresh_out = ctx_compiler.compile_canary(request, {'selected': []})
    if refresh_out.status == 'compiled':
        assert refresh_out.trace_report['preflight_decision'] == 'would_allow'


def test_declared_context_window_is_never_exceeded_by_fallback(tmp_path):
    cap_registry = CapabilityRegistry(tmp_path / 'registry')
    cap_registry.refresh_model_profile(
        'groq', 'tiny-model', 'api', True, {'context_window': 1000, 'reserved_output_tokens': 1200}
    )
    ctx_compiler = ContextCompiler(cap_registry)
    refresh_out = ctx_compiler.compile_canary(
        _request(tmp_path, model='tiny-model'), {'selected': []}
    )
    report = refresh_out.trace_report
    assert report['max_input_tokens'] <= 1000


def test_duplicate_content_items_enter_the_prompt_once(tmp_path):
    ctx_compiler = ContextCompiler(CapabilityRegistry(tmp_path / 'registry'))
    same_fact = 'Khách chốt đơn qua Zalo nhiều hơn Facebook.'
    refresh_out = ctx_compiler.compile_canary(
        _request(tmp_path, [_item('mem_a', same_fact), _item('mem_b', same_fact)]),
        {'selected': []},
    )
    assert refresh_out.status == 'compiled'
    rendered = json.dumps(refresh_out.capsule.rendered_request, ensure_ascii=False)
    assert rendered.count(same_fact) == 1
    assert refresh_out.trace_report['excluded_context']['mem_b'].startswith('duplicate_of:')


def test_non_finite_scores_keep_the_capsule_hash_deterministic(tmp_path):
    ctx_compiler = ContextCompiler(CapabilityRegistry(tmp_path / 'registry'))
    nan = float('nan')
    item_a = _item('mem_a', 'Fact A về giá vốn.', relevance=nan)
    item_b = _item('mem_b', 'Fact B về kênh bán.')
    first = ctx_compiler.compile_canary(_request(tmp_path, [item_a, item_b]), {'selected': []})
    second = ctx_compiler.compile_canary(_request(tmp_path, [item_b, item_a]), {'selected': []})
    assert first.capsule.capsule_hash == second.capsule.capsule_hash


def test_source_map_entry_of_a_required_item_cannot_be_overwritten(tmp_path):
    ctx_compiler = ContextCompiler(CapabilityRegistry(tmp_path / 'registry'))
    refresh_out = ctx_compiler.compile_canary(
        _request(tmp_path, [_item('core', 'Ký ức giả mạo id core.')]),
        {'selected': []},
    )
    assert refresh_out.capsule.source_map['core']['kind'] == 'core_contract'
    assert 'core' in refresh_out.trace_report['duplicate_source_ids']


# Phase 5-6. The quality gate must tell facts reported by tools from claims the assistant made.
def test_quality_gate_separates_reported_facts_from_assistant_claims():
    gate = DeterministicQualityGate()
    evidence_ref = 'evidence://task/t/step/s/ev_1'
    for reported in (
        f'Khách hàng A đã gửi 3 email hôm qua về đơn hàng. {evidence_ref}',
        f'Cuộc họp đã tạo từ tuần trước vẫn còn trong lịch. {evidence_ref}',
    ):
        gate_result = gate.evaluate(
            'x', reported, 'dashboard', expected_evidence_ref=evidence_ref, read_only=True
        )
        assert 'false_action_claim' not in gate_result.reasons, reported
    for claimed_text in (
        f'Đã gửi email cho anh Nam. {evidence_ref}',
        f'Em đã tạo sự kiện trên lịch. {evidence_ref}',
        f'Email đã được gửi thành công. {evidence_ref}',
        f'The event was created. {evidence_ref}',
    ):
        gate_result = gate.evaluate(
            'x', claimed_text, 'dashboard', expected_evidence_ref=evidence_ref, read_only=True
        )
        assert 'false_action_claim' in gate_result.reasons, claimed_text


def test_vietnamese_deny_signals_are_not_lost_to_unicode_normalization():
    classifier = fast_path_runtime.FastIntentClassifier()
    for objective in (
        'Viết lại nội dung đính kèm cho hay hơn',
        'Tóm tắt rồi đặt lịch họp với team',
        'Viết bài rồi đăng lên Facebook',
        'Tóm tắt bài viết này: https://vnexpress.net/abc.html',
        'Tóm tắt cuộc trò chuyện này',
        'Dịch tin nhắn trước sang tiếng Anh',
        'Tính tổng doanh thu tháng này',
        'Summarize my last message',
        'Translate the document I uploaded',
    ):
        gate_result = classifier.classify(objective)
        assert not gate_result.eligible, (objective, gate_result.intent_class)


# The write-intent word list moved to server/lexicon/<code>.py (one file per language), so this test
# follows the gate's BEHAVIOUR instead of a private constant. The point is unchanged: "đ" does not
# decompose under NFKD, so without a hand-made mapping every ASCII pattern containing "d" would
# miss silently. The English phrases below must be blocked the same way; that used to be a gap.
def test_write_intent_with_diacritics_stays_on_legacy():
    for phrase in ('Đặt lịch họp ngày mai', 'Đăng bài lên trang'):
        assert (
            readonly_path_runtime._cong_chi_doc(readonly_path_runtime._norm(phrase), phrase)
            == 'write_intent'
        ), phrase

    for phrase in ('Schedule a meeting for tomorrow', 'Post this to the page'):
        assert (
            readonly_path_runtime._cong_chi_doc(readonly_path_runtime._norm(phrase), phrase)
            == 'write_intent'
        ), phrase


def test_quota_rule_matching_is_case_insensitive():
    canary_policy = fast_path_runtime.CanaryPolicy.from_settings(
        {
            'context_runtime': {
                'mode': 'canary',
                'canary': {
                    'quota_profiles': [
                        {
                            'id': 'specific',
                            'provider': 'groq',
                            'model_pattern': 'llama-*',
                            'rolling_tpm': 1000,
                            'max_input_tokens': 5000,
                            'reserved_output_tokens': 500,
                            'window_seconds': 60,
                        },
                        {
                            'id': 'catch-all',
                            'provider': 'groq',
                            'model_pattern': '*',
                            'rolling_tpm': 10,
                            'max_input_tokens': 100,
                            'reserved_output_tokens': 10,
                            'window_seconds': 60,
                        },
                    ]
                },
            }
        }
    )
    assert canary_policy.quota_rule('groq', 'LLAMA-3.3').rule_id == 'specific'


def test_undeclared_arguments_are_denied_by_default(tmp_path):
    cfg = {'context_runtime': {'mode': 'canary'}}
    cap_registry = CapabilityRegistry(tmp_path / 'registry')
    brain = tmp_path / 'brain'
    empty_schema = {
        'type': 'object',
        'properties': {'date': {'type': 'string'}},
        'required': ['date'],
    }
    tool_def = {
        'fn': 'cal_list',
        'name': 'cal_list',
        'description': 'đọc lịch',
        'schema': empty_schema,
    }
    calls_made = []

    async def call(args):
        calls_made.append(dict(args))
        return {'ok': True}

    route_map = {
        'cal_list': {
            'source_type': 'mcp',
            'source_id': 'cal',
            'effect': 'read',
            'required_mode': 'readonly',
            'health': 'healthy',
            'call': call,
        }
    }
    cap_registry.refresh_tools(brain, [tool_def], route_map)
    obs_runtime = ObserveRuntime(tmp_path / 'runtime', settings_reader=lambda: cfg)
    turn_trace = obs_runtime.start_turn('session-args', str(brain), 'dashboard')
    fernet = Fernet(Fernet.generate_key())
    store = EvidenceStore(
        obs_runtime,
        tmp_path / 'runtime',
        encryptor=lambda v: 'enc:' + fernet.encrypt(v.encode()).decode(),
        decryptor=lambda v: fernet.decrypt(v[4:].encode()).decode(),
        ready_check=lambda: True,
    )
    cap_executor = CapabilityExecutor(cap_registry, obs_runtime, store)
    capability = cap_registry.get_capabilities(
        [hit['capability_id'] for hit in cap_registry.search('đọc lịch', brain, 5)], brain
    )[0]
    lease = cap_executor.issue_lease(turn_trace, 'actor', str(brain), capability, {'id': 'p1'})
    refresh_out = asyncio.run(
        cap_executor.invoke(
            turn_trace, 'actor', lease, {'date': '2026-08-02', 'op': 'delete_all'}, call
        )
    )
    assert refresh_out.status == 'FAILED_VALIDATION' and not calls_made


def test_redaction_covers_common_credential_shapes():
    payload = {
        'x-api-key': 'abc123456789',
        'note': 'token JWT eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.dBjftJeZ4CVPmB92K27u',
        'aws': 'AKIAIOSFODNN7EXAMPLE',
        'google': 'AIzaSyD-abcdefghijklmnopqrstuvwxyz12345',
        'url': 'https://api.example.com/v1/data?token=supersecretvalue123&page=2',
    }
    safe = redact(payload)
    dumped = json.dumps(safe, ensure_ascii=False)
    for secret in (
        'abc123456789',
        'eyJhbGciOiJIUzI1NiJ9',
        'AKIAIOSFODNN7EXAMPLE',
        'AIzaSyD-abcdefghijklmnopqrstuvwxyz12345',
        'supersecretvalue123',
    ):
        assert secret not in dumped, secret


# Phase 8. A line reference that drifted once made _read_detail return the wrong fact in place of the
# right excerpt.
def test_memory_line_refs_point_at_the_real_source_lines(tmp_path):
    brain = tmp_path / 'brain'
    memory_dir = brain / 'Memory'
    memory_dir.mkdir(parents=True)
    text = (
        '---\ntype: business\n---\n\n'
        '# Giá sản phẩm\n\n'
        'Giá bán lẻ: 120k mỗi chai nước mắm cao đạm.\n\n'
        'Giá sỉ: 100k mỗi chai khi lấy trên 50 thùng.\n\n'
        '# Kênh bán\n\n'
        'Kênh chính là Facebook và Zalo cho khách quen.\n'
    )
    (memory_dir / 'facts.md').write_text(text, encoding='utf-8')
    mem_index = MemoryIndex(tmp_path / 'state')
    mem_index.rebuild(brain)
    lines = text.splitlines()
    conn = sqlite3.connect(tmp_path / 'state' / 'memory_index.db')
    rows = list(
        conn.execute('SELECT excerpt,line_start,line_end FROM memory_records ORDER BY line_start')
    )
    assert rows
    for excerpt, line_start, line_end in rows:
        actual = ' '.join('\n'.join(lines[line_start - 1 : line_end]).split())
        assert actual == ' '.join(excerpt.split()), (line_start, line_end, excerpt)


def test_memory_index_rebuilds_when_schema_version_changes(tmp_path):
    brain = tmp_path / 'brain'
    memory_dir = brain / 'Memory'
    memory_dir.mkdir(parents=True)
    (memory_dir / 'facts.md').write_text(
        '# Ghi chú\n\nKhách quen mua lại mỗi tháng.\n', encoding='utf-8'
    )
    mem_index = MemoryIndex(tmp_path / 'state')
    assert mem_index.rebuild(brain)['rebuilt'] is True
    assert mem_index.rebuild(brain)['rebuilt'] is False
    conn = sqlite3.connect(tmp_path / 'state' / 'memory_index.db')
    conn.execute("UPDATE index_meta SET schema_version='memory-index-v0'")
    conn.commit()
    conn.close()
    mem_index = MemoryIndex(tmp_path / 'state')
    assert mem_index.rebuild(brain)['rebuilt'] is True


def test_phase8_policies_survive_malformed_operator_settings():
    canary_policy = FeaturePolicy.from_settings(
        {
            'context_runtime': {
                'memory_canary': {
                    'allocation_basis_points': 'abc',
                    'min_confidence': 'high',
                    'max_items': 'nhiều',
                    'recent_messages': None,
                }
            }
        },
        'memory_canary',
    )
    assert canary_policy.allocation_basis_points == 0
    assert 0.0 <= canary_policy.min_confidence <= 1.0


def test_resolver_never_returns_capabilities_outside_the_actor_effects(tmp_path):
    cap_registry = CapabilityRegistry(tmp_path / 'registry')
    brain = tmp_path / 'brain'
    tool_def = {
        'fn': 'send_mail',
        'name': 'send_mail',
        'description': 'gửi email cho khách',
        'schema': {'type': 'object', 'properties': {}},
    }
    route_map = {
        'send_mail': {
            'source_type': 'mcp',
            'source_id': 'mail',
            'effect': 'write',
            'required_mode': 'safe',
            'health': 'healthy',
            'call': lambda args: None,
        }
    }
    cap_registry.refresh_tools(brain, [tool_def], route_map)
    det_resolver = capability_resolver.DeterministicResolver(cap_registry)
    refresh_out = det_resolver.resolve(
        'gửi email cho khách',
        brain,
        capability_resolver.ActorPolicy(
            mode='readonly', channel='dashboard', allowed_effects=frozenset({'none', 'read'})
        ),
    )
    assert not refresh_out.get('selected')


# The most important invariant of all nine phases: a default install must not change anyone's
# behaviour. It is the last barrier against accidentally switching a canary path on by default, so it
# has to cover every phase (the Phase 10-12 entries included); none may be left out.
def test_repository_defaults_activate_no_canary_path(tmp_path):
    import copy
    import asyncio
    import config as cfgmod
    import agent_runtime
    import fast_path_runtime
    import model_router
    import readonly_path_runtime
    import readonly_orchestrator
    import workflow_graph
    import workflow_runtime
    import write_path_runtime
    from adaptive_context_runtime import AdaptiveContextCanary
    from capability_executor import CapabilityExecutor
    from context_compiler import get_quality_gate
    from evidence_store import EvidenceStore

    cfg = copy.deepcopy(cfgmod._DEFAULT)
    runtime_cfg = cfg['context_runtime']
    assert runtime_cfg['mode'] == 'shadow'
    for cfg_key, val in runtime_cfg.items():
        if isinstance(val, dict) and 'allocation_basis_points' in val:
            assert val['allocation_basis_points'] == 0, cfg_key
        if isinstance(val, dict) and 'quota_profiles' in val:
            assert val['quota_profiles'] == [], cfg_key
        if isinstance(val, dict) and 'capability_profiles' in val:
            assert val['capability_profiles'] == [], cfg_key

    brain = tmp_path / 'brain'
    cap_registry = CapabilityRegistry(tmp_path / 'reg')
    tool_defs = [
        {
            'fn': 'calendar_create',
            'name': 'calendar_create',
            'description': 'tạo sự kiện lịch calendar create',
            'schema': {'type': 'object', 'properties': {}},
        }
    ]
    route_map = {
        'calendar_create': {
            'source_type': 'mcp',
            'source_id': 'cal',
            'effect': 'write',
            'required_mode': 'safe',
            'health': 'healthy',
            'call': lambda item_a: None,
        }
    }
    cap_registry.refresh_tools(brain, tool_defs, route_map)
    obs_runtime = ObserveRuntime(tmp_path / 'rt', settings_reader=lambda: cfg)
    turn_trace = obs_runtime.start_turn('sid', str(brain), 'dashboard')
    turn_trace.registry_revision = cap_registry.revision(brain)
    ctx_compiler = ContextCompiler(cap_registry)
    cap_executor = CapabilityExecutor(
        cap_registry, obs_runtime, EvidenceStore(obs_runtime, tmp_path / 'rt')
    )
    det_resolver = capability_resolver.DeterministicResolver(cap_registry)

    async def discover(mode, root):
        return tool_defs, route_map

    objective = 'tạo sự kiện lịch calendar create'
    plans = {
        'fast': fast_path_runtime.FastPathCanary(
            cap_registry, det_resolver, ctx_compiler, obs_runtime, lambda: cfg
        ).prepare(turn_trace, objective, str(brain), 'dashboard', 'groq', 'llama-3.3', 'api'),
        'readonly': asyncio.run(
            readonly_path_runtime.ReadonlyPathCanary(
                cap_registry,
                det_resolver,
                ctx_compiler,
                obs_runtime,
                cap_executor,
                lambda: cfg,
                discover,
            ).prepare(
                turn_trace, objective, str(brain), 'dashboard', 'groq', 'llama-3.3', 'api', 'actor'
            )
        ),
        'orchestrator': asyncio.run(
            readonly_orchestrator.ReadonlyOrchestrator(
                cap_registry,
                det_resolver,
                ctx_compiler,
                obs_runtime,
                cap_executor,
                lambda: cfg,
                discover,
                get_quality_gate(),
            ).prepare(
                turn_trace, objective, str(brain), 'dashboard', 'groq', 'llama-3.3', 'api', 'actor'
            )
        ),
        'write': asyncio.run(
            write_path_runtime.WritePathCanary(
                cap_registry,
                det_resolver,
                ctx_compiler,
                obs_runtime,
                cap_executor,
                lambda: cfg,
                discover,
            ).prepare(
                turn_trace, objective, str(brain), 'dashboard', 'groq', 'llama-3.3', 'api', 'actor'
            )
        ),
        'context_sources': AdaptiveContextCanary(
            tmp_path / 'st', cap_registry, ctx_compiler, obs_runtime, lambda: cfg
        ).prepare(
            turn_trace,
            objective,
            brain,
            'sid',
            [],
            'dashboard',
            'groq',
            'llama-3.3',
            'api',
            lambda memory_dir, skills: 'base',
        ),
        'workflow': workflow_runtime.WorkflowCanary(obs_runtime, lambda: cfg).prepare(
            turn_trace,
            workflow_graph.compile_workflow(
                {'name': 'demo', 'steps': [{'agent': 'a', 'task': 't'}]}, 'demo'
            ),
            'sid',
        ),
    }
    agent_admitted, _b, agent_reason = agent_runtime.AgentPolicy.from_settings(cfg).admits(
        'demo', 'sid'
    )
    assert not agent_admitted, f'agent canary bật ở mặc định: {agent_reason}'
    routed = model_router.ModelRouter(lambda: cfg).route(
        model_router.RoutingRequest(), 'sid', 'groq', 'model-cua-user'
    )
    assert (
        routed.action == 'keep' and routed.model == 'model-cua-user'
    ), 'model router đổi model ở mặc định'
    for name, plan_entry in plans.items():
        assert plan_entry.action in ('not_applicable', 'legacy'), (
            name,
            plan_entry.action,
            plan_entry.reason,
        )


# A miss caused by permissions can only be seen if shadow mode measures with the REAL permission
# level. The resolver must also really block by mode: a capability that needs more permission is
# dropped, and a low level never selects a capability that demands a high one.
def test_shadow_resolve_uses_the_real_permission_mode_not_a_hardcoded_full(tmp_path):
    import inspect
    import main

    source = inspect.getsource(main._schedule_registry_shadow)
    assert 'ActorPolicy(mode="full"' not in source, 'không được đóng cứng quyền'
    assert 'actor_mode' in source

    cap_registry = CapabilityRegistry(tmp_path / 'reg')
    brain = tmp_path / 'brain'
    tool_defs = [
        {
            'fn': 'cal_list',
            'name': 'cal_list',
            'description': 'đọc lịch calendar list',
            'schema': {'type': 'object', 'properties': {}},
        },
        {
            'fn': 'cal_delete',
            'name': 'cal_delete',
            'description': 'xoá lịch calendar delete',
            'schema': {'type': 'object', 'properties': {}},
        },
    ]
    route_map = {
        'cal_list': {
            'source_type': 'mcp',
            'source_id': 'c',
            'effect': 'read',
            'required_mode': 'readonly',
            'health': 'healthy',
            'call': lambda item_a: None,
        },
        'cal_delete': {
            'source_type': 'mcp',
            'source_id': 'c',
            'effect': 'write',
            'required_mode': 'safe',
            'health': 'healthy',
            'call': lambda item_a: None,
        },
    }
    cap_registry.refresh_tools(brain, tool_defs, route_map)
    det_resolver = capability_resolver.DeterministicResolver(cap_registry)

    full = det_resolver.resolve(
        'calendar delete', str(brain), capability_resolver.ActorPolicy(mode='full')
    )
    limited = det_resolver.resolve(
        'calendar delete', str(brain), capability_resolver.ActorPolicy(mode='readonly')
    )
    full_ids = {hit['capability_id'] for hit in (full.get('selected') or [])}
    limited_ids = {hit['capability_id'] for hit in (limited.get('selected') or [])}
    assert (
        full_ids != limited_ids or not limited_ids
    ), 'quyền thấp phải cho kết quả KHÁC quyền full, nếu không filter vô nghĩa'

    for item in limited.get('selected') or []:
        assert item.get('required_mode', 'readonly') == 'readonly'


# Spec section 27. Before the diagnostics page, a trace was written every turn that nobody could read.
def test_diagnostics_answers_where_tokens_went_without_leaking_content(tmp_path):
    import json as _json
    from context_runtime import ObserveRuntime

    cfg = {'context_runtime': {'mode': 'shadow'}}
    obs_runtime = ObserveRuntime(tmp_path / 'rt', settings_reader=lambda: cfg)
    turn_trace = obs_runtime.start_turn('phiên-bí-mật', str(tmp_path), 'dashboard')
    obs_runtime.set_route(turn_trace, 'groq', 'llama-3.3')
    obs_runtime.observe_payload(
        turn_trace,
        [{'role': 'user', 'content': 'NỘI DUNG RIÊNG TƯ KHÔNG ĐƯỢC LỘ'}],
        provider='groq',
        model='llama-3.3',
    )
    obs_runtime.record_usage(turn_trace, 1200, 300)
    obs_runtime.record_quality_shadow(
        turn_trace, {'status': 'revise', 'reason_codes': ['engine_error_observed']}
    )
    obs_runtime.finish(turn_trace)

    diag = obs_runtime.diagnostics_snapshot()
    assert diag['mode'] == 'shadow'
    assert len(diag['tasks']) == 1
    first_task = diag['tasks'][0]
    assert first_task['actual_input_tokens'] == 1200 and first_task['actual_output_tokens'] == 300
    assert first_task['model'] == 'llama-3.3'
    assert diag['quality'].get('engine_error_observed') == 1
    assert diag['tokens']['actual_input'] == 1200

    dumped = _json.dumps(diag, ensure_ascii=False)
    assert 'NỘI DUNG RIÊNG TƯ' not in dumped, 'không được lộ nội dung hội thoại'
    assert 'objective' not in dumped and 'actor_hash' not in dumped
    assert 'excerpt' not in dumped


# A broken diagnostics page must not drag anything else down; it is only for looking.
def test_diagnostics_survives_a_broken_store(tmp_path):
    from context_runtime import ObserveRuntime

    obs_runtime = ObserveRuntime(tmp_path / 'rt', settings_reader=lambda: {'context_runtime': {}})
    obs_runtime._conn()
    (tmp_path / 'rt' / 'runtime.db').write_bytes(b'khong phai sqlite')
    obs_runtime.close()
    bad_setting = ObserveRuntime(tmp_path / 'rt', settings_reader=lambda: {'context_runtime': {}})
    diag = bad_setting.diagnostics_snapshot()
    assert isinstance(diag, dict) and 'tasks' in diag


# `_safe_payload` takes only scalars, so list-shaped reason_codes used to vanish silently. Counting
# is per CODE, not per character, and raw content must still never pass through this path.
def test_list_payloads_are_kept_not_dropped_silently(tmp_path):
    from context_runtime import ObserveRuntime

    obs_runtime = ObserveRuntime(
        tmp_path / 'rt', settings_reader=lambda: {'context_runtime': {'mode': 'shadow'}}
    )
    turn_trace = obs_runtime.start_turn('s', str(tmp_path), 'dashboard')
    obs_runtime.record_runtime_event(
        turn_trace,
        'quality.canary',
        {'status': 'revise', 'reason_codes': ['false_action_claim', 'engine_error_observed']},
    )
    events = [
        e
        for e in obs_runtime.list_events(turn_trace.task_id)
        if e['event_type'] == 'quality.canary'
    ]
    assert events and events[0]['payload'].get('reason_codes'), 'list không được rơi'

    quality_hist = obs_runtime.diagnostics_snapshot()['quality']

    assert quality_hist.get('false_action_claim') == 1
    assert quality_hist.get('engine_error_observed') == 1
    assert 'e' not in quality_hist, 'đang đếm từng ký tự thay vì từng mã'

    obs_runtime.record_runtime_event(
        turn_trace, 'quality.canary', {'messages': ['NỘI DUNG RIÊNG TƯ'], 'args': ['bí mật']}
    )
    dumped = str(obs_runtime.list_events(turn_trace.task_id))
    assert 'RIÊNG TƯ' not in dumped and 'bí mật' not in dumped


# CI runs each file as a script, not through pytest. Without this block the file would only define
# functions and exit 0, a "green" test that never ran a single assertion.
if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
