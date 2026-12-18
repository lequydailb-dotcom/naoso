"""Context runtime phases 0 and 1: observe every turn, record only sizes and states.

Nothing a user or a tool wrote may reach the runtime database; the tests below plant
recognisable secrets and then look for them in the raw file bytes.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401

import json
import sqlite3
from pathlib import Path

from context_runtime import (
    ObserveRuntime,
    bind_trace,
    current_trace,
    payload_attribution,
    reset_trace,
)


def _settings(mode='observe', retention=14):
    return {
        'context_runtime': {
            'estimate_chars_per_token': 3.0,
            'mode': mode,
            'retention_days': retention,
            # Deliberately on: phases 0-1 must force it off even after a hand edit.
            'store_content': True,
        }
    }


def _runtime(path, mode='observe'):
    return ObserveRuntime(path, settings_reader=lambda: _settings(mode))


def _read_json(relative):
    return json.loads((ROOT / relative).read_text(encoding='utf-8'))


def _one(db, sql, *params):
    return db.execute(sql, params).fetchone()


def test_payload_attribution_only_returns_sizes() -> None:
    private_text = 'noi dung rieng khong duoc luu'
    messages = [{'role': 'system', 'content': 'luat'}, {'role': 'user', 'content': private_text}]
    tools = [{'name': 'demo', 'schema': {'type': 'object'}}]
    sizes = payload_attribution(messages, tools, chars_per_token=3.0)
    assert sizes['system_chars'] == 4
    assert sizes['user_chars'] == len(private_text)
    assert sizes['message_count'] == 2
    assert sizes['tool_count'] == 1
    assert private_text not in json.dumps(sizes, ensure_ascii=False)


def test_payload_attribution_splits_scaling_sources_without_storing_them() -> None:
    sectioned_prompt = '\n'.join(
        [
            'CORE PRIVATE',
            '# === BỘ NHỚ DÀI HẠN (nạp sẵn) ===',
            'MEMORY PRIVATE',
            '# === SKILL KHẢ DỤNG (router) ===',
            'SKILL PRIVATE',
            '# === KÊNH HỘI THOẠI HIỆN TẠI ===',
            'CHANNEL PRIVATE',
        ]
    )
    conversation = [
        {'role': 'system', 'content': sectioned_prompt},
        {'role': 'system', 'content': 'ROLLING SUMMARY PRIVATE'},
        {'role': 'user', 'content': 'OLD USER PRIVATE'},
        {'role': 'assistant', 'content': 'OLD ASSISTANT PRIVATE'},
        {'role': 'user', 'content': 'CURRENT USER PRIVATE'},
    ]
    sizes = payload_attribution(conversation)
    # Each prompt section is measured on its own, so growth can be traced to its source.
    assert sizes['core_contract_chars'] > 0
    assert sizes['memory_index_chars'] > 0
    assert sizes['skill_router_chars'] > 0
    assert sizes['channel_contract_chars'] > 0
    assert sizes['unclassified_system_chars'] == len('ROLLING SUMMARY PRIVATE')
    assert sizes['history_user_chars'] == len('OLD USER PRIVATE')
    assert sizes['current_user_chars'] == len('CURRENT USER PRIVATE')
    serialized = json.dumps(sizes, ensure_ascii=False)
    for marker in ('CORE PRIVATE', 'MEMORY PRIVATE', 'SKILL PRIVATE', 'CURRENT USER PRIVATE'):
        assert marker not in serialized


def test_runtime_lifecycle_reconciles_usage_and_never_persists_content(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    trace = runtime.start_turn('sid-1', r'D:\brain\demo', 'dashboard')
    assert trace is not None

    user_secret = 'SECRET USER MESSAGE 123456'
    system_secret = 'SECRET SYSTEM PROMPT 654321'
    tool_secret = 'SECRET TOOL DESCRIPTION 777777'
    runtime.set_route(trace, 'groq', 'llama-test')
    runtime.observe_payload(
        trace,
        [{'role': 'system', 'content': system_secret}, {'role': 'user', 'content': user_secret}],
        [{'name': 'demo', 'description': tool_secret}],
        provider='groq',
        model='llama-test',
    )
    runtime.record_usage(trace, 321, 45)
    runtime.finish(trace)

    task = runtime.get_task(trace.task_id)
    assert task['status'] == 'COMPLETED'
    assert task['runtime_version'] == 'adaptive-v7'
    assert task['resolver_policy_version']
    assert task['compiler_policy_version']
    assert task['registry_revision']
    assert task['model_profile_revision']

    events = runtime.list_events(trace.task_id)
    expected_sequence = [
        'task.started',
        'route.observed',
        'payload.observed',
        'usage.observed',
        'task.finished',
    ]
    assert [event['event_type'] for event in events] == expected_sequence
    observed = next(
        event['payload'] for event in events if event['event_type'] == 'payload.observed'
    )
    assert observed['message_count'] == 2
    assert observed['tool_count'] == 1
    assert 'content' not in observed

    runtime.close()
    db_path = tmp_path / 'runtime.db'
    db_bytes = db_path.read_bytes()
    for secret in (user_secret, system_secret, tool_secret):
        assert secret.encode('utf-8') not in db_bytes

    db = sqlite3.connect(db_path)
    step_tokens = _one(
        db,
        'SELECT estimated_input_tokens,actual_input_tokens,actual_output_tokens '
        'FROM runtime_steps WHERE id=?',
        trace.step_id,
    )
    assert step_tokens[0] > 0
    assert step_tokens[1:] == (321, 45)
    reservation_rows = db.execute(
        'SELECT status FROM quota_reservations WHERE task_id=?', (trace.task_id,)
    ).fetchall()
    assert [row[0] for row in reservation_rows] == ['RECONCILED']


def test_multiround_usage_is_accumulated_and_reservations_reconcile_one_by_one(
    tmp_path,
) -> None:
    runtime = _runtime(tmp_path)
    trace = runtime.start_turn('sid', 'brain', 'dashboard')
    one_message = [{'role': 'user', 'content': 'synthetic'}]
    round_one = runtime.observe_payload(trace, one_message, provider='groq', model='m')
    round_two = runtime.observe_payload(trace, one_message, provider='groq', model='m')

    # Usage arrives once per round; each report settles one reservation.
    runtime.record_usage(trace, 100, 10)
    db = sqlite3.connect(tmp_path / 'runtime.db')
    status_counts = db.execute(
        'SELECT status,COUNT(*) FROM quota_reservations GROUP BY status'
    ).fetchall()
    assert status_counts == [('OBSERVED', 1), ('RECONCILED', 1)]

    runtime.record_usage(trace, 200, 20)
    actual_tokens = _one(
        db,
        'SELECT actual_input_tokens,actual_output_tokens FROM runtime_steps WHERE id=?',
        trace.step_id,
    )
    assert actual_tokens == (300, 30)
    estimated = _one(
        db, 'SELECT estimated_input_tokens FROM runtime_steps WHERE id=?', trace.step_id
    )[0]
    assert estimated == round_one['estimated_input_tokens'] + round_two['estimated_input_tokens']
    reconciled = _one(db, "SELECT COUNT(*) FROM quota_reservations WHERE status='RECONCILED'")[0]
    assert reconciled == 2
    runtime.finish(trace)


def test_budget_deadline_evidence_ref_and_optimistic_version_guard(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    trace = runtime.start_turn(
        'sid',
        'brain',
        'dashboard',
        token_budget={'input_tokens': 12000, 'enforced': False},
        deadline_seconds=60,
    )
    evidence_id = runtime.add_evidence_ref(trace, 'tool_result', 'PRIVATE SOURCE REF')
    assert evidence_id and evidence_id.startswith('re_')

    db_path = tmp_path / 'runtime.db'
    db = sqlite3.connect(db_path)
    budget_json, deadline_at, version = _one(
        db, 'SELECT budget_json,deadline_at,version FROM runtime_tasks WHERE id=?', trace.task_id
    )
    assert json.loads(budget_json)['input_tokens'] == 12000
    assert deadline_at is not None
    assert version == 1
    assert b'PRIVATE SOURCE REF' not in db_path.read_bytes()

    # Someone else bumps the version first: finishing must back off and log the conflict.
    db.execute('UPDATE runtime_tasks SET version=2 WHERE id=?', (trace.task_id,))
    db.commit()
    assert runtime.finish(trace) is False
    task_state = _one(db, 'SELECT status,version FROM runtime_tasks WHERE id=?', trace.task_id)
    assert task_state == ('RUNNING', 2)
    last_event = _one(
        db,
        'SELECT event_type FROM runtime_events WHERE task_id=? ORDER BY seq DESC LIMIT 1',
        trace.task_id,
    )[0]
    assert last_event == 'task.version_conflict'


def test_mode_off_creates_no_database(tmp_path) -> None:
    runtime = _runtime(tmp_path, mode='off')
    assert runtime.start_turn('sid', 'brain', 'dashboard') is None
    assert not (tmp_path / 'runtime.db').exists()


def test_trace_context_is_task_local(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    trace = runtime.start_turn('sid', 'brain', 'dashboard')
    binding = bind_trace(trace)
    try:
        assert current_trace() is trace
    finally:
        reset_trace(binding)
    assert current_trace() is None
    runtime.close()


def test_gold_fixture_is_synthetic_and_structurally_complete() -> None:
    gold = _read_json('tests/fixtures/context_runtime_gold.json')
    assert gold['privacy'] == 'synthetic-only'
    assert len(gold['cases']) >= 5
    seen_ids = set()
    for case in gold['cases']:
        assert case['id'] not in seen_ids
        seen_ids.add(case['id'])
        assert case['objective']
        assert isinstance(case['allowed_capabilities'], list)
        assert isinstance(case['forbidden_effects'], list)
        assert case['required_contracts']


def test_legacy_prompt_contract_baseline() -> None:
    system_prompt = (ROOT / 'CLAUDE.md').read_text(encoding='utf-8')
    contracts = _read_json('tests/fixtures/context_runtime_prompt_contract.json')['contracts']
    for contract in contracts:
        assert any(phrase in system_prompt for phrase in contract['any_of']), contract['id']


def test_context_runtime_default_is_shadow_and_metadata_only() -> None:
    import config
    import context_runtime

    runtime_source = (SERVER / 'context_runtime.py').read_text(encoding='utf-8')
    assert config._DEFAULT['context_runtime']['mode'] == 'shadow'
    assert "policy['store_content'] = False" in runtime_source
    # These keys must be in the runtime's deny list.
    for field in ('content', 'prompt', 'messages', 'objective', 'query', 'secret'):
        assert field in context_runtime._REDACTED_KEYS


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
