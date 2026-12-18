"""Phase 5 fast path: a small canary that answers plain questions with one direct model call.

These tests pin who may enter (allocation, channel, intent), how the shared token quota is
admitted, and that the defaults shipped in config.py keep the canary switched off.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401

import asyncio
import inspect
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

from capability_registry import CapabilityRegistry
from capability_resolver import DeterministicResolver
from context_compiler import ContextCompiler
from context_runtime import ObserveRuntime
from fast_path_runtime import (
    CanaryPolicy,
    FastIntentClassifier,
    FastPathCanary,
    FastPathPlan,
    stable_bucket,
)

ENTROPY_QUESTION = 'Giải thích entropy là gì'
FULL_ALLOCATION = 10_000


def canary_settings(allocation=FULL_ALLOCATION, rolling_tpm=12_000, mode='canary'):
    """Runtime settings with one Groq quota profile; every knob a test needs is a keyword."""
    groq_profile = {
        'id': 'groq-test',
        'provider': 'groq',
        'model_pattern': 'llama-*',
        'rolling_tpm': rolling_tpm,
        'max_input_tokens': 8000,
        'reserved_output_tokens': 600,
        'window_seconds': 60,
    }
    canary = {
        'policy_version': 'test-fast-v1',
        'allocation_basis_points': allocation,
        'salt': 'test-salt-v1',
        'channels': ['dashboard'],
        'provider_kinds': ['api'],
        'registry_max_age_seconds': 900,
        'estimator_safety_factor': 1.35,
        'quota_profiles': [groq_profile],
    }
    return {'context_runtime': {'mode': mode, 'retention_days': 14, 'canary': canary}}


def build_stack(tmp_path, settings=None):
    """Wire an isolated registry, resolver, compiler and runtime into one canary."""
    settings = settings or canary_settings()

    def read_settings():
        return settings

    brain = tmp_path / 'brain'
    registry = CapabilityRegistry(tmp_path / 'registry')
    registry.refresh_tools(brain, [], {})
    runtime = ObserveRuntime(tmp_path / 'runtime', settings_reader=read_settings)
    trace = runtime.start_turn('session-alpha', str(brain), 'dashboard')
    # In production the runtime singleton reads the revision of the production registry. This
    # stack uses its own registry, so its revision is pinned on the trace before admission.
    trace.registry_revision = registry.revision(brain)
    canary = FastPathCanary(
        registry,
        DeterministicResolver(registry),
        ContextCompiler(registry),
        runtime,
        settings_reader=read_settings,
    )
    return brain, registry, runtime, trace, canary


def ask_groq(canary, trace, brain, prompt=ENTROPY_QUESTION, channel='dashboard'):
    return canary.prepare(trace, prompt, str(brain), channel, 'groq', 'llama-3.3', 'api')


# Policy and intent, no runtime needed


def test_stable_bucket_is_deterministic_and_session_scoped():
    assert stable_bucket('sid-a', 'v1') == stable_bucket('sid-a', 'v1')
    assert stable_bucket('sid-a', 'v1') != stable_bucket('sid-b', 'v1')
    assert 0 <= stable_bucket('sid-a', 'v1') < 10_000


def test_policy_is_disabled_without_explicit_allocation_and_hard_quota():
    policy = CanaryPolicy.from_settings({'context_runtime': {'mode': 'canary'}})
    assert policy.allocation_basis_points == 0
    assert policy.quota_rule('groq', 'llama-3') is None


def test_classifier_is_conservative_for_live_tool_write_memory_and_attachments():
    classifier = FastIntentClassifier()
    assert classifier.classify(ENTROPY_QUESTION).eligible
    assert classifier.classify('Viết cho anh 5 tiêu đề về học tập').eligible
    # Anything needing live data, files, a write, past memory or the web stays on the full path.
    needs_full_path = (
        'Thời tiết hôm nay thế nào?',
        'Đọc file trong vault giúp anh',
        'Xóa lịch họp ngày mai',
        'Anh đã nói gì với em lần trước?',
        'Kiểm tra giúp anh trên internet',
    )
    for prompt in needs_full_path:
        assert not classifier.classify(prompt).eligible, prompt
    assert not classifier.classify('Tóm tắt nội dung', has_attachments=True).eligible


def test_phase5_defaults_remain_non_impacting():
    import config

    runtime = config._DEFAULT['context_runtime']
    assert runtime['mode'] == 'shadow'
    assert runtime['canary']['allocation_basis_points'] == 0


# Canary decisions


def test_canary_compiles_small_identity_capsule_and_pins_task(tmp_path):
    brain, registry, runtime, trace, canary = build_stack(tmp_path)
    plan = ask_groq(canary, trace, brain)
    assert plan.action == 'execute'
    assert plan.execution_path == 'fast'
    assert plan.reservation_id.startswith('qa_')
    assert len(plan.messages) == 2
    system_prompt = plan.messages[0]['content']
    assert 'provider=groq' in system_prompt and 'model=llama-3.3' in system_prompt
    assert ENTROPY_QUESTION == plan.messages[1]['content']
    assert len(json.dumps(plan.messages, ensure_ascii=False)) < 5000

    task = runtime.get_task(trace.task_id)
    assert task['execution_path'] == 'fast'
    assert task['canary_policy_version'] == 'test-fast-v1'
    event_types = [event['event_type'] for event in runtime.list_events(trace.task_id)]
    assert any(kind == 'quota.admitted' for kind in event_types)

    # The question itself must never be written into the runtime database.
    runtime.close()
    stored = (tmp_path / 'runtime' / 'runtime.db').read_bytes()
    assert ENTROPY_QUESTION.encode('utf-8') not in stored
    registry.close()


def test_fast_workload_reduces_total_input_not_just_one_prompt(tmp_path):
    brain, registry, runtime, first_trace, canary = build_stack(
        tmp_path, canary_settings(rolling_tpm=1_000_000)
    )
    workload = (
        ENTROPY_QUESTION,
        'Viết cho anh 5 tiêu đề về học tập',
        'Tóm tắt đoạn sau: hệ thống tốt cần quan sát được và có đường rollback.',
        'Phân biệt throughput và latency',
        'Brainstorm 10 ý tưởng tên cho ứng dụng ghi chú',
    )
    fast_tokens = 0
    for turn, prompt in enumerate(workload):
        if turn == 0:
            trace = first_trace
        else:
            trace = runtime.start_turn(f'session-{turn}', str(brain), 'dashboard')
        trace.registry_revision = registry.revision(brain)
        plan = ask_groq(canary, trace, brain, prompt)
        assert plan.action == 'execute', (prompt, plan.reason)
        fast_tokens += plan.estimated_input_tokens

    # The legacy baseline is built from a committed synthetic fixture, never from a real brain:
    # brains/ is git-ignored (so CI would always fail), and Phase 0 forbids benchmarks touching
    # user data that has not been redacted.
    fixture = ROOT / 'tests' / 'fixtures' / 'legacy_memory_baseline.md'
    legacy_prompt_chars = len((ROOT / 'CLAUDE.md').read_text(encoding='utf-8'))
    legacy_prompt_chars += len(fixture.read_text(encoding='utf-8'))
    legacy_tokens_estimate = len(workload) * (legacy_prompt_chars // 4)
    assert fast_tokens < legacy_tokens_estimate * 0.25


def test_tool_candidate_and_stale_registry_fall_back_prior_model(tmp_path):
    brain, registry, runtime, trace, canary = build_stack(tmp_path)
    matching_tool = {
        'name': 'explain_entropy',
        'description': 'Giải thích entropy',
        'schema': {'type': 'object', 'properties': {}},
    }
    registry.refresh_tools(brain, [matching_tool], {})
    trace.registry_revision = registry.revision(brain)
    plan = ask_groq(canary, trace, brain)
    assert plan.action == 'legacy'
    assert plan.reason in ('capability_selected', 'capability_ambiguous')


def test_zero_allocation_and_non_dashboard_never_enter_fast_path(tmp_path):
    brain, _, _, trace, canary = build_stack(tmp_path, canary_settings(allocation=0))
    no_allocation = ask_groq(canary, trace, brain)
    assert no_allocation.action == 'legacy' and no_allocation.reason == 'outside_allocation'

    other_brain, _, _, other_trace, other_canary = build_stack(
        tmp_path / 'second', canary_settings()
    )
    from_telegram = ask_groq(other_canary, other_trace, other_brain, channel='telegram')
    assert from_telegram.action == 'legacy' and from_telegram.reason == 'channel_not_allowed'


def test_execution_path_is_pinned_even_if_rollout_config_changes(tmp_path):
    settings = canary_settings(allocation=0)
    brain, registry, runtime, trace, canary = build_stack(tmp_path, settings)
    before_rollout = ask_groq(canary, trace, brain)
    settings['context_runtime']['canary']['allocation_basis_points'] = FULL_ALLOCATION
    after_rollout = ask_groq(canary, trace, brain)
    assert before_rollout.execution_path == 'legacy'
    assert after_rollout.execution_path == 'legacy'
    decisions = [
        event
        for event in runtime.list_events(trace.task_id)
        if event['event_type'] == 'canary.decision'
    ]
    assert len(decisions) == 1


# Quota admission


def test_known_over_quota_is_rejected_without_messages_or_reservation(tmp_path):
    brain, registry, runtime, trace, canary = build_stack(
        tmp_path, canary_settings(rolling_tpm=100)
    )
    plan = ask_groq(canary, trace, brain)
    assert plan.action == 'reject'
    assert not plan.messages
    database = sqlite3.connect(tmp_path / 'runtime' / 'runtime.db')
    admitted = database.execute(
        "SELECT COUNT(*) FROM quota_reservations WHERE status='ADMITTED'"
    ).fetchone()[0]
    assert admitted == 0


def test_atomic_rolling_quota_admission_rejects_concurrent_overcommit(tmp_path):
    runtime = ObserveRuntime(tmp_path, settings_reader=lambda: canary_settings())
    traces = [runtime.start_turn(f's-{i}', 'brain', 'dashboard') for i in range(10)]

    def reserve_300_of_1000(trace):
        return runtime.admit_quota(trace, 'groq', 'm', 250, 50, 1000, 60)

    with ThreadPoolExecutor(max_workers=10) as pool:
        admissions = list(pool.map(reserve_300_of_1000, traces))
    # Ten racing turns at 300 tokens each against 1000: exactly three may get in.
    assert sum(admission.allowed for admission in admissions) == 3
    assert all(admission.reason in ('admitted', 'rolling_tpm') for admission in admissions)


def test_admission_accounts_for_recent_legacy_usage_too(tmp_path):
    """Tokens a legacy turn just spent must be subtracted from what the canary may admit.

    Since `quota_scheduler` exists, real usage is recorded through `usage_store.record`, and the
    reservation table only tracks what is still in flight (so nothing is counted twice). In
    production both calls always happen as a pair (a separate test locks that), so this test
    makes both to follow the real path.
    """
    import quota_scheduler
    import usage_store

    quota_scheduler.reset()
    runtime = ObserveRuntime(tmp_path, settings_reader=lambda: canary_settings())
    legacy_turn = runtime.start_turn('legacy', 'brain', 'dashboard')
    long_message = [{'role': 'user', 'content': 'x' * 1200}]
    runtime.observe_payload(legacy_turn, long_message, provider='groq', model='m')
    usage_store.record('groq', 'm', 700, 100)
    runtime.record_usage(legacy_turn, 700, 100)

    canary_turn = runtime.start_turn('canary', 'brain', 'dashboard')
    admission = runtime.admit_quota(canary_turn, 'groq', 'm', 150, 100, 1000, 60)
    assert not admission.allowed
    assert admission.used_tokens == 800
    assert admission.remaining_tokens == 200
    quota_scheduler.reset()


def test_phase5_schema_migrates_existing_shadow_database_in_place(tmp_path):
    database_path = tmp_path / 'runtime.db'
    # The two tables exactly as the shadow phase created them, before Phase 5 columns existed.
    shadow_schema = """
        CREATE TABLE runtime_tasks (
          id TEXT PRIMARY KEY, session_id TEXT NOT NULL, brain TEXT NOT NULL,
          channel TEXT NOT NULL, status TEXT NOT NULL, version INTEGER NOT NULL,
          runtime_version TEXT NOT NULL, resolver_policy_version TEXT NOT NULL,
          compiler_policy_version TEXT NOT NULL, registry_revision TEXT NOT NULL,
          model_profile_revision TEXT NOT NULL, budget_json TEXT NOT NULL DEFAULT '{}',
          deadline_at REAL, created_at REAL NOT NULL, updated_at REAL NOT NULL
        );
        CREATE TABLE quota_reservations (
          id TEXT PRIMARY KEY, task_id TEXT NOT NULL, step_id TEXT NOT NULL,
          provider TEXT NOT NULL, model TEXT NOT NULL, input_reserved INTEGER NOT NULL,
          output_reserved INTEGER NOT NULL, status TEXT NOT NULL,
          expires_at REAL NOT NULL, created_at REAL NOT NULL
        );
    """
    shadow = sqlite3.connect(database_path)
    shadow.executescript(shadow_schema)
    shadow.close()

    runtime = ObserveRuntime(tmp_path, settings_reader=lambda: canary_settings())
    runtime._conn()
    migrated = sqlite3.connect(database_path)

    def column_names(table):
        return {row[1] for row in migrated.execute(f'PRAGMA table_info({table})')}

    assert {'execution_path', 'canary_bucket', 'canary_policy_version'} <= column_names(
        'runtime_tasks'
    )
    assert {'actual_input_tokens', 'actual_output_tokens'} <= column_names('quota_reservations')


# Executor


def test_fast_executor_uses_exactly_one_direct_model_stream(monkeypatch):
    import main

    stream_calls = []

    async def two_events():
        yield {'type': 'meta', 'model': 'llama-test'}
        yield {'type': 'text', 'content': 'Câu trả lời'}

    def recording_stream(provider, key, model, messages, reasoning):
        stream_calls.append((provider, model, messages))
        return two_events()

    class RecordingSocket:
        def __init__(self):
            self.events = []

        async def send_text(self, raw):
            self.events.append(json.loads(raw))

    monkeypatch.setattr(main, '_api_stream', recording_stream)
    socket = RecordingSocket()
    plan = FastPathPlan(
        action='execute',
        reason='admitted',
        execution_path='fast',
        messages=({'role': 'system', 'content': 'core'}, {'role': 'user', 'content': 'question'}),
        capsule_hash='hash',
        estimated_input_tokens=10,
    )
    run = main._execute_fast_path(
        plan, 'groq', 'key', 'llama-test', 'off', socket, 'sid', None, 'question'
    )
    text, model = asyncio.run(run)
    assert text == 'Câu trả lời' and model == 'llama-test'
    assert len(stream_calls) == 1
    assert [event['type'] for event in socket.events] == ['stream', 'response']
    # No tool loop and no compaction may sneak into the fast executor.
    executor_source = inspect.getsource(main._execute_fast_path)
    assert '_api_stream_mcp' not in executor_source
    assert 'compaction.' not in executor_source


if __name__ == '__main__':
    # CI runs each file as a plain script, not through pytest. Without this block the file would
    # only define functions and exit 0: green, with not one assertion ever executed.
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
