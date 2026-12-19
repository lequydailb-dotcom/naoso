"""Context runtime, phases 0 and 1: every turn is observed, but only sizes and states are kept.

The privacy promise is checked the blunt way: plant secrets that are easy to spot, run a turn,
then search the raw bytes of the runtime database for them.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401

import json
import sqlite3

import context_runtime as crt

CHARS_PER_TOKEN = 3.0


def make_runtime(folder, mode='observe'):
    """An ObserveRuntime whose settings say store_content=True, which phases 0-1 must override."""
    policy = {
        'mode': mode,
        'retention_days': 14,
        'estimate_chars_per_token': CHARS_PER_TOKEN,
        'store_content': True,
    }
    return crt.ObserveRuntime(folder, settings_reader=lambda: {'context_runtime': policy})


def fixture_json(name):
    return json.loads((ROOT / 'tests' / 'fixtures' / name).read_text(encoding='utf-8'))


def row(conn, query, *args):
    return conn.execute(query, args).fetchone()


# --- payload_attribution: a pure function, sizes in and sizes out ---------------------------


def test_payload_attribution_only_returns_sizes() -> None:
    hidden = 'noi dung rieng khong duoc luu'
    result = crt.payload_attribution(
        [{'role': 'system', 'content': 'luat'}, {'role': 'user', 'content': hidden}],
        [{'name': 'demo', 'schema': {'type': 'object'}}],
        chars_per_token=CHARS_PER_TOKEN,
    )
    assert result['system_chars'] == len('luat')
    assert result['user_chars'] == len(hidden)
    assert (result['message_count'], result['tool_count']) == (2, 1)
    assert hidden not in json.dumps(result, ensure_ascii=False)


def test_payload_attribution_splits_scaling_sources_without_storing_them() -> None:
    headers = {
        'MEMORY PRIVATE': '# === BỘ NHỚ DÀI HẠN (nạp sẵn) ===',
        'SKILL PRIVATE': '# === SKILL KHẢ DỤNG (router) ===',
        'CHANNEL PRIVATE': '# === KÊNH HỘI THOẠI HIỆN TẠI ===',
    }
    prompt_lines = ['CORE PRIVATE']
    for body, header in headers.items():
        prompt_lines += [header, body]
    turns = [
        ('system', '\n'.join(prompt_lines)),
        ('system', 'ROLLING SUMMARY PRIVATE'),
        ('user', 'OLD USER PRIVATE'),
        ('assistant', 'OLD ASSISTANT PRIVATE'),
        ('user', 'CURRENT USER PRIVATE'),
    ]
    result = crt.payload_attribution([{'role': r, 'content': c} for r, c in turns])

    # One counter per prompt section, so any growth can be pinned on its source.
    for key in (
        'core_contract_chars',
        'memory_index_chars',
        'skill_router_chars',
        'channel_contract_chars',
    ):
        assert result[key] > 0, key
    expected_lengths = {
        'unclassified_system_chars': 'ROLLING SUMMARY PRIVATE',
        'history_user_chars': 'OLD USER PRIVATE',
        'current_user_chars': 'CURRENT USER PRIVATE',
    }
    for key, text in expected_lengths.items():
        assert result[key] == len(text), key

    dumped = json.dumps(result, ensure_ascii=False)
    leaked = [
        m
        for m in ('CORE PRIVATE', 'MEMORY PRIVATE', 'SKILL PRIVATE', 'CURRENT USER PRIVATE')
        if m in dumped
    ]
    assert not leaked


# --- one turn from start to finish ---------------------------------------------------------


def test_runtime_lifecycle_reconciles_usage_and_never_persists_content(tmp_path) -> None:
    runtime, db_file = make_runtime(tmp_path), tmp_path / 'runtime.db'
    secrets = {
        'user': 'SECRET USER MESSAGE 123456',
        'system': 'SECRET SYSTEM PROMPT 654321',
        'tool': 'SECRET TOOL DESCRIPTION 777777',
    }
    trace = runtime.start_turn('sid-1', r'D:\brain\demo', 'dashboard')
    assert trace is not None, 'observe mode must hand back a trace'

    runtime.set_route(trace, 'groq', 'llama-test')
    runtime.observe_payload(
        trace,
        [
            {'role': 'system', 'content': secrets['system']},
            {'role': 'user', 'content': secrets['user']},
        ],
        [{'name': 'demo', 'description': secrets['tool']}],
        provider='groq',
        model='llama-test',
    )
    runtime.record_usage(trace, 321, 45)
    runtime.finish(trace)

    record = runtime.get_task(trace.task_id)
    assert record['status'] == 'COMPLETED'
    assert record['runtime_version'] == 'adaptive-v7'
    for stamp in (
        'resolver_policy_version',
        'compiler_policy_version',
        'registry_revision',
        'model_profile_revision',
    ):
        assert record[stamp], stamp

    history = runtime.list_events(trace.task_id)
    assert [e['event_type'] for e in history] == [
        'task.started',
        'route.observed',
        'payload.observed',
        'usage.observed',
        'task.finished',
    ]
    payload_event = [e['payload'] for e in history if e['event_type'] == 'payload.observed'][0]
    assert payload_event['message_count'] == 2
    assert payload_event['tool_count'] == 1
    assert 'content' not in payload_event

    runtime.close()
    raw = db_file.read_bytes()
    for text in secrets.values():
        assert text.encode('utf-8') not in raw

    conn = sqlite3.connect(db_file)
    estimated, actual_in, actual_out = row(
        conn,
        'SELECT estimated_input_tokens,actual_input_tokens,actual_output_tokens '
        'FROM runtime_steps WHERE id=?',
        trace.step_id,
    )
    assert estimated > 0
    assert (actual_in, actual_out) == (321, 45)
    statuses = [
        s
        for (s,) in conn.execute(
            'SELECT status FROM quota_reservations WHERE task_id=?', (trace.task_id,)
        )
    ]
    assert statuses == ['RECONCILED']


def test_multiround_usage_is_accumulated_and_reservations_reconcile_one_by_one(
    tmp_path,
) -> None:
    runtime = make_runtime(tmp_path)
    trace = runtime.start_turn('sid', 'brain', 'dashboard')
    synthetic = [{'role': 'user', 'content': 'synthetic'}]
    rounds = [
        runtime.observe_payload(trace, synthetic, provider='groq', model='m') for _ in range(2)
    ]
    conn = sqlite3.connect(tmp_path / 'runtime.db')

    def step_value(columns):
        return row(conn, f'SELECT {columns} FROM runtime_steps WHERE id=?', trace.step_id)

    # A usage report per round, and each report settles exactly one reservation.
    runtime.record_usage(trace, 100, 10)
    grouped = conn.execute(
        'SELECT status,COUNT(*) FROM quota_reservations GROUP BY status'
    ).fetchall()
    assert grouped == [('OBSERVED', 1), ('RECONCILED', 1)]

    runtime.record_usage(trace, 200, 20)
    assert step_value('actual_input_tokens,actual_output_tokens') == (300, 30)
    assert step_value('estimated_input_tokens')[0] == sum(
        r['estimated_input_tokens'] for r in rounds
    )
    settled = row(conn, "SELECT COUNT(*) FROM quota_reservations WHERE status='RECONCILED'")
    assert settled[0] == 2
    runtime.finish(trace)


def test_budget_deadline_evidence_ref_and_optimistic_version_guard(tmp_path) -> None:
    runtime, db_file = make_runtime(tmp_path), tmp_path / 'runtime.db'
    trace = runtime.start_turn(
        'sid',
        'brain',
        'dashboard',
        token_budget={'input_tokens': 12000, 'enforced': False},
        deadline_seconds=60,
    )
    ref_id = runtime.add_evidence_ref(trace, 'tool_result', 'PRIVATE SOURCE REF')
    assert ref_id and ref_id.startswith('re_')

    conn = sqlite3.connect(db_file)
    task_row = row(
        conn,
        'SELECT budget_json,deadline_at,version FROM runtime_tasks WHERE id=?',
        trace.task_id,
    )
    assert json.loads(task_row[0])['input_tokens'] == 12000
    assert task_row[1] is not None
    assert task_row[2] == 1
    assert b'PRIVATE SOURCE REF' not in db_file.read_bytes()

    # Another writer bumps the version first; finish must give up and record the clash.
    conn.execute('UPDATE runtime_tasks SET version=2 WHERE id=?', (trace.task_id,))
    conn.commit()
    assert runtime.finish(trace) is False
    assert row(conn, 'SELECT status,version FROM runtime_tasks WHERE id=?', trace.task_id) == (
        'RUNNING',
        2,
    )
    newest = row(
        conn,
        'SELECT event_type FROM runtime_events WHERE task_id=? ORDER BY seq DESC LIMIT 1',
        trace.task_id,
    )
    assert newest[0] == 'task.version_conflict'


def test_mode_off_creates_no_database(tmp_path) -> None:
    assert make_runtime(tmp_path, mode='off').start_turn('sid', 'brain', 'dashboard') is None
    assert not (tmp_path / 'runtime.db').exists()


def test_trace_context_is_task_local(tmp_path) -> None:
    runtime = make_runtime(tmp_path)
    trace = runtime.start_turn('sid', 'brain', 'dashboard')
    token = crt.bind_trace(trace)
    inside = crt.current_trace()
    crt.reset_trace(token)
    assert inside is trace
    assert crt.current_trace() is None
    runtime.close()


# --- fixtures and defaults that the later phases build on ----------------------------------


def test_gold_fixture_is_synthetic_and_structurally_complete() -> None:
    gold = fixture_json('context_runtime_gold.json')
    assert gold['privacy'] == 'synthetic-only'
    cases = gold['cases']
    assert len(cases) >= 5
    ids = [c['id'] for c in cases]
    assert len(ids) == len(set(ids))
    for case in cases:
        assert case['objective']
        assert isinstance(case['allowed_capabilities'], list)
        assert isinstance(case['forbidden_effects'], list)
        assert case['required_contracts']


def test_legacy_prompt_contract_baseline() -> None:
    claude_md = (ROOT / 'CLAUDE.md').read_text(encoding='utf-8')
    for contract in fixture_json('context_runtime_prompt_contract.json')['contracts']:
        assert any(p in claude_md for p in contract['any_of']), contract['id']


def test_context_runtime_default_is_shadow_and_metadata_only() -> None:
    import config

    assert config._DEFAULT['context_runtime']['mode'] == 'shadow'
    source = (SERVER / 'context_runtime.py').read_text(encoding='utf-8')
    assert "policy['store_content'] = False" in source
    # The deny list must cover every one of these keys.
    missing = {'content', 'prompt', 'messages', 'objective', 'query', 'secret'} - set(
        crt._REDACTED_KEYS
    )
    assert not missing


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
