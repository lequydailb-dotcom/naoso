"""Phase 9: write tools, gated per capability group.

What the phase must prove (spec section 24): zero duplicate writes; a restart never re-runs an action
that already finished; an UNKNOWN outcome is either reconciled or parked safely; a tool with no way
to reconcile stays on the legacy path; and the audit trail ties together task, step, capability
revision and provider request id.
"""

from _paths import SERVER  # noqa: E402,F401

import asyncio
import inspect
import json
import re
import sqlite3
from typing import NamedTuple

from cryptography.fernet import Fernet

import write_path_runtime
from capability_executor import CapabilityExecutor, idempotency_key
from capability_registry import CapabilityRegistry
from capability_resolver import DeterministicResolver
from context_compiler import ContextCompiler
from context_runtime import ObserveRuntime
from evidence_store import EvidenceStore
from write_path_runtime import WritePathCanary, WritePolicy, parse_confirmation

SESSION = 'session-phase9'
EVENT_ARGS = {'calendar_id': 'primary', 'start': '2026-08-05T09:00', 'title': 'Review'}
ASK_BLOCK = re.compile(r'<!--\s*NAOTA_ASK:\s*([\s\S]*?)\s*-->')


def write_profile(**changes):
    base = {
        'id': 'calendar-write',
        'source_type': 'mcp',
        'name_pattern': 'calendar_create',
        'timeout_seconds': 5,
        'lease_ttl_seconds': 300,
        'resource_lock_fields': ['calendar_id', 'start'],
        'reconcile_capability_id': '',
        'reconcile_success_marker': 'review 09:00',
    }
    return {**base, **changes}


def canary_settings(allocation=10_000, rolling=200_000, profiles=None, mode='canary'):
    quota = {
        'id': 'groq-test',
        'provider': 'groq',
        'model_pattern': 'llama-*',
        'rolling_tpm': rolling,
        'max_input_tokens': 8000,
        'reserved_output_tokens': 600,
        'window_seconds': 60,
    }
    if profiles is None:
        profiles = [write_profile(allow_unreconcilable=True)]
    write_canary = {
        'policy_version': 'test-write-v1',
        'allocation_basis_points': allocation,
        'channels': ['dashboard'],
        'provider_kinds': ['api'],
        'min_resolver_score': 0.40,
        'capability_profiles': profiles,
    }
    return {
        'context_runtime': {
            'mode': mode,
            'canary': {'quota_profiles': [quota]},
            'write_canary': write_canary,
        }
    }


CREATE_SCHEMA = {
    'type': 'object',
    'properties': {
        'calendar_id': {'type': 'string'},
        'start': {'type': 'string'},
        'title': {'type': 'string'},
    },
    'required': ['calendar_id', 'start', 'title'],
    'additionalProperties': False,
}


def create_tool(schema=None):
    return {
        'fn': 'calendar_create',
        'name': 'calendar_create',
        'server': 'calendar',
        'description': 'calendar create event tạo sự kiện lịch',
        'schema': schema or CREATE_SCHEMA,
    }


def list_tool():
    return {
        'fn': 'calendar_list',
        'name': 'calendar_list',
        'server': 'calendar',
        'description': 'calendar list đọc danh sách sự kiện',
        'schema': {'type': 'object', 'properties': {}},
    }


def calendar_route(call, effect='write', mode='safe'):
    return {
        'source_type': 'mcp',
        'source_id': 'calendar',
        'effect': effect,
        'required_mode': mode,
        'health': 'healthy',
        'call': call,
    }


class Rig(NamedTuple):
    """Everything one test needs: registry, runtime, evidence store, executor and the canary."""

    brain: object
    registry: CapabilityRegistry
    runtime: ObserveRuntime
    trace: object
    store: EvidenceStore
    executor: CapabilityExecutor
    canary: WritePathCanary
    calls: list
    routes: dict


def build_rig(tmp_path, settings=None, tools=None, routes=None, calls=None):
    settings = settings or canary_settings()
    brain = tmp_path / 'brain'
    calls = [] if calls is None else calls

    async def create_event(args):
        calls.append(dict(args))
        return {'event_id': 'evt_1', 'title': args.get('title')}

    if tools is None:
        tools = [create_tool()]
    if routes is None:
        routes = {'calendar_create': calendar_route(create_event)}

    registry = CapabilityRegistry(tmp_path / 'registry')
    registry.refresh_tools(brain, tools, routes)
    runtime = ObserveRuntime(tmp_path / 'runtime', settings_reader=lambda: settings)
    trace = runtime.start_turn(SESSION, str(brain), 'dashboard')
    trace.registry_revision = registry.revision(brain)

    fernet = Fernet(Fernet.generate_key())
    store = EvidenceStore(
        runtime,
        tmp_path / 'runtime',
        encryptor=lambda plain: 'enc:' + fernet.encrypt(plain.encode()).decode(),
        decryptor=lambda sealed: fernet.decrypt(sealed[4:].encode()).decode(),
        ready_check=lambda: True,
    )
    executor = CapabilityExecutor(registry, runtime, store)

    async def discover(mode, root):
        return tools, routes

    canary = WritePathCanary(
        registry,
        DeterministicResolver(registry),
        ContextCompiler(registry),
        runtime,
        executor,
        lambda: settings,
        discover,
    )
    return Rig(brain, registry, runtime, trace, store, executor, canary, calls, routes)


def admit(rig, objective='tạo sự kiện lịch calendar create event'):
    pending = rig.canary.prepare(
        rig.trace, objective, str(rig.brain), 'dashboard', 'groq', 'llama-3.3', 'api', 'actor-1'
    )
    return asyncio.run(pending)


def propose(rig, plan, args, session=SESSION):
    return rig.canary.register_proposal(rig.trace, plan, args, session)


def run_confirmed(rig, plan, invocation, call, args, timeout=5):
    """Run the confirmed write for `invocation` (an id or an already loaded ledger row)."""
    row = rig.runtime.get_invocation(invocation) if isinstance(invocation, str) else invocation
    return rig.canary.execute_confirmed(rig.trace, row, call, args, timeout, plan.lease.actor_hash)


def confirm_now(rig, plan, invocation_id, call=None, args=None, timeout=5):
    call = call or rig.routes['calendar_create']['call']
    return asyncio.run(run_confirmed(rig, plan, invocation_id, call, args or EVENT_ARGS, timeout))


def confirmation_text(registered):
    return f"XAC NHAN {registered['confirmation_code']}"


def write_row_count(tmp_path):
    db = sqlite3.connect(tmp_path / 'runtime' / 'runtime.db')
    return db.execute("SELECT COUNT(*) FROM runtime_invocations WHERE effect='write'").fetchone()[0]


def reopen_runtime(tmp_path):
    settings = canary_settings()
    return ObserveRuntime(tmp_path / 'runtime', settings_reader=lambda: settings)


class RecordingSocket:
    def __init__(self):
        self.events = []

    async def send_text(self, raw):
        self.events.append(json.loads(raw))


class SilentSocket:
    async def send_text(self, raw):
        pass


def planner_returning(arguments, model='m', tokens_in=10, tokens_out=5, log=None):
    async def fake_plan(*args):
        if log is not None:
            log.append(args)
        return {
            'status': 'ok',
            'arguments': dict(arguments),
            'model': model,
            'input': tokens_in,
            'output': tokens_out,
        }

    return fake_plan


def wire_main(monkeypatch, main, rig, planner):
    """Point main.py's write-path globals at this rig and silence usage recording."""
    monkeypatch.setattr(main.engine, 'single_tool_plan', planner)
    monkeypatch.setattr(main, '_CAPABILITY_EXECUTOR', rig.executor)
    monkeypatch.setattr(main, '_CAPABILITY_REGISTRY', rig.registry)
    monkeypatch.setattr(main, '_CONTEXT_RUNTIME', rig.runtime)
    monkeypatch.setattr(main, '_WRITE_PATH', rig.canary)
    monkeypatch.setattr(main, '_brain_root', lambda b: str(rig.brain))
    monkeypatch.setattr(main.usage_store, 'record', lambda *a, **k: None)


# ---- admission ----


def test_shipped_defaults_are_off_and_closed():
    import config

    write_block = config._DEFAULT['context_runtime']['write_canary']
    assert write_block['allocation_basis_points'] == 0
    assert write_block['capability_profiles'] == []
    policy = WritePolicy.from_settings({'context_runtime': {'mode': 'canary'}})
    assert policy.allocation_basis_points == 0
    assert policy.capability_profiles == ()


def test_no_enabled_group_means_nothing_writes(tmp_path):
    rig = build_rig(tmp_path, canary_settings(profiles=[]))
    plan = admit(rig)
    assert plan.action == 'not_applicable' and plan.reason == 'no_write_group_enabled'
    assert not rig.calls


def test_capability_not_on_allowlist_goes_legacy(tmp_path):
    other_group = [write_profile(name_pattern='mail_*', allow_unreconcilable=True)]
    rig = build_rig(tmp_path, canary_settings(profiles=other_group))
    plan = admit(rig)
    assert plan.action == 'legacy' and plan.reason == 'capability_not_allowlisted'
    assert not rig.calls


def test_capability_that_cannot_reconcile_goes_legacy(tmp_path):
    """Spec: a tool with no reconcile path uses legacy unless the operator explicitly accepts it."""
    rig = build_rig(tmp_path, canary_settings(profiles=[write_profile()]))
    plan = admit(rig)
    assert plan.action == 'legacy' and plan.reason == 'capability_cannot_reconcile'


def test_dangerous_or_read_capabilities_get_no_write_lease(tmp_path):
    def no_op(args):
        return None

    dangerous = {'calendar_create': calendar_route(no_op, effect='dangerous', mode='full')}
    assert admit(build_rig(tmp_path / 'danger', routes=dangerous)).action != 'propose'

    read_only = {'calendar_create': calendar_route(no_op, effect='read', mode='readonly')}
    assert admit(build_rig(tmp_path / 'read', routes=read_only)).action != 'propose'


def test_admission_offers_exactly_one_schema_and_holds_quota(tmp_path):
    rig = build_rig(tmp_path)
    plan = admit(rig)
    assert plan.action == 'propose' and plan.execution_path == 'write'
    function = plan.tool_spec['function']
    assert function['name'] == 'calendar_create'
    assert function['parameters'] == create_tool()['schema']
    assert plan.lease.allowed_effect == 'write'
    assert plan.reservation_id.startswith('qa_')
    assert not rig.calls, 'admission must never touch the tool'


# ---- confirmation ----


def test_proposal_does_not_run_and_needs_the_exact_code(tmp_path):
    rig = build_rig(tmp_path)
    plan = admit(rig)
    registered = propose(rig, plan, EVENT_ARGS)
    assert registered['status'] == 'prepared'
    assert not rig.calls, 'a proposal must not touch the tool'

    for loose_reply in ('ok', 'đồng ý', 'ừ làm đi', 'yes', 'xác nhận'):
        assert rig.canary.pending_for(SESSION, loose_reply).action != 'execute', loose_reply
    confirmed = rig.canary.pending_for(SESSION, confirmation_text(registered))
    assert confirmed.action == 'execute'
    assert confirmed.invocation['status'] == 'PREPARED'


def test_confirmed_write_runs_once_and_a_replay_is_rejected(tmp_path):
    rig = build_rig(tmp_path)
    plan = admit(rig)
    registered = propose(rig, plan, EVENT_ARGS)

    first = confirm_now(rig, plan, registered['invocation_id'])
    assert first['status'] == 'SUCCEEDED' and len(rig.calls) == 1

    # Typing the code a second time: the ledger row is CONSUMED, so nothing is waiting.
    assert rig.canary.pending_for(SESSION, confirmation_text(registered)).action != 'execute'
    replay = confirm_now(rig, plan, registered['invocation_id'])
    assert replay['status'] == 'REJECTED' and len(rig.calls) == 1


def test_repeating_an_intent_reuses_its_idempotency_row(tmp_path):
    rig = build_rig(tmp_path)
    plan = admit(rig)
    first = propose(rig, plan, EVENT_ARGS)
    second = propose(rig, plan, EVENT_ARGS)
    assert first['status'] == 'prepared' and second['status'] == 'duplicate'
    assert second['invocation_id'] == first['invocation_id']
    assert write_row_count(tmp_path) == 1


def test_another_write_to_the_same_slot_is_locked(tmp_path):
    rig = build_rig(tmp_path)
    plan = admit(rig)
    assert propose(rig, plan, EVENT_ARGS)['status'] == 'prepared'
    renamed = {**EVENT_ARGS, 'title': 'Review lần hai'}
    assert propose(rig, plan, renamed)['status'] == 'locked'
    # A different resource (another time slot) is still free.
    moved = {**EVENT_ARGS, 'start': '2026-08-06T09:00'}
    assert propose(rig, plan, moved)['status'] == 'prepared'


def test_arguments_edited_after_approval_are_rejected(tmp_path):
    rig = build_rig(tmp_path)
    plan = admit(rig)
    registered = propose(rig, plan, EVENT_ARGS)
    edited = {**EVENT_ARGS, 'title': 'Chuyển tiền'}
    result = confirm_now(rig, plan, registered['invocation_id'], args=edited)
    assert result['status'] == 'FAILED_VALIDATION' and not rig.calls


# ---- UNKNOWN and reconcile ----


def test_timeout_turns_unknown_and_never_retries(tmp_path):
    rig = build_rig(tmp_path)
    plan = admit(rig)
    registered = propose(rig, plan, EVENT_ARGS)

    async def never_returns(args):
        rig.calls.append(dict(args))
        await asyncio.sleep(5)

    result = confirm_now(rig, plan, registered['invocation_id'], call=never_returns, timeout=1)
    assert result['status'] == 'UNKNOWN'
    row = rig.runtime.get_invocation(registered['invocation_id'])
    assert row['status'] == 'UNKNOWN' and row['error_code'] == 'write_timeout'
    # The lock stays held: no new write may land on the same resource.
    assert propose(rig, plan, {**EVENT_ARGS, 'title': 'khác'})['status'] == 'locked'
    assert len(rig.calls) == 1, 'an UNKNOWN write is never run again'


def test_unknown_is_settled_by_reading_not_by_rewriting(tmp_path):
    calls = []

    async def slow_create(args):
        calls.append(dict(args))
        await asyncio.sleep(5)

    async def list_events(_args):
        return {'events': ['review 09:00']}

    routes = {
        'calendar_create': calendar_route(slow_create),
        'calendar_list': calendar_route(list_events, effect='read', mode='readonly'),
    }
    tools = [create_tool(), list_tool()]
    probe = CapabilityRegistry(tmp_path / 'probe')
    probe.refresh_tools(tmp_path / 'brain', tools, routes)
    matches = probe.search('đọc danh sách', tmp_path / 'brain', 10)
    list_capability = next(m['capability_id'] for m in matches if m['name'] == 'calendar_list')
    profiles = [
        write_profile(
            reconcile_capability_id=list_capability, reconcile_success_marker='review 09:00'
        )
    ]
    rig = build_rig(
        tmp_path, canary_settings(profiles=profiles), tools=tools, routes=routes, calls=calls
    )
    plan = admit(rig)
    registered = propose(rig, plan, EVENT_ARGS)
    outcome = confirm_now(rig, plan, registered['invocation_id'], call=slow_create, timeout=1)
    assert outcome['status'] == 'UNKNOWN'

    row = rig.runtime.get_invocation(registered['invocation_id'])
    reconciled = asyncio.run(
        rig.canary.reconcile_unknown(rig.trace, row, str(rig.brain), profiles[0])
    )
    assert reconciled['status'] == 'SUCCEEDED' and reconciled['landed'] is True
    assert len(rig.calls) == 1, 'reconcile may only READ, never rerun the write'
    assert rig.runtime.get_invocation(registered['invocation_id'])['status'] == 'SUCCEEDED'


def test_restart_parks_running_writes_as_unknown(tmp_path):
    rig = build_rig(tmp_path)
    plan = admit(rig)
    registered = propose(rig, plan, EVENT_ARGS)
    rig.runtime.start_write_invocation(
        rig.trace, registered['invocation_id'], plan.lease.actor_hash
    )
    rig.runtime.close()

    # A fresh process opening the same database file.
    reopened = reopen_runtime(tmp_path)
    stale = reopened.sweep_stale_writes(max_running_seconds=0)
    assert [item['id'] for item in stale] == [registered['invocation_id']]
    row = reopened.get_invocation(registered['invocation_id'])
    assert row['status'] == 'UNKNOWN' and row['error_code'] == 'process_restart'
    assert not rig.calls, 'a restart never reruns a write by itself'


def test_finished_write_survives_restart_without_repeating(tmp_path):
    rig = build_rig(tmp_path)
    plan = admit(rig)
    registered = propose(rig, plan, EVENT_ARGS)
    confirm_now(rig, plan, registered['invocation_id'])
    rig.runtime.close()

    reopened = reopen_runtime(tmp_path)
    assert reopened.sweep_stale_writes(max_running_seconds=0) == []
    assert reopened.get_invocation(registered['invocation_id'])['status'] == 'SUCCEEDED'
    # The same intent after a restart still produces the same idempotency key.
    lease = plan.lease
    key = idempotency_key(
        rig.trace.task_id, plan.logical_action_id, lease.capability_id, lease.revision, EVENT_ARGS
    )
    assert key == reopened.get_invocation(registered['invocation_id'])['idempotency_key']
    assert len(rig.calls) == 1


def test_tool_error_counts_as_definitely_not_run(tmp_path):
    async def rejecting(args):
        return 'ERROR: calendar rejected the event'

    rig = build_rig(tmp_path, routes={'calendar_create': calendar_route(rejecting)})
    plan = admit(rig)
    registered = propose(rig, plan, EVENT_ARGS)
    result = confirm_now(rig, plan, registered['invocation_id'], call=rejecting)
    assert result['status'] == 'FAILED_FINAL'
    # An explicit error means it did not happen, so the lock is freed for a new intent.
    assert propose(rig, plan, {**EVENT_ARGS, 'title': 'thử lại'})['status'] == 'prepared'


# ---- audit ----


def test_audit_ties_task_step_revision_and_evidence(tmp_path):
    rig = build_rig(tmp_path)
    plan = admit(rig)
    registered = propose(rig, plan, EVENT_ARGS)
    confirm_now(rig, plan, registered['invocation_id'])
    row = rig.runtime.get_invocation(registered['invocation_id'])
    assert row['task_id'] == rig.trace.task_id and row['step_id'] == rig.trace.step_id
    assert row['capability_revision'] == plan.lease.revision
    assert row['result_evidence_id'] and row['idempotency_key']
    event_types = {event['event_type'] for event in rig.runtime.list_events(rig.trace.task_id)}
    assert {'write.prepared', 'write.started', 'write.finished'} <= event_types


def test_ledger_never_keeps_raw_arguments(tmp_path):
    rig = build_rig(tmp_path)
    plan = admit(rig)
    private_title = 'Bí mật không được lưu thô'
    args = {**EVENT_ARGS, 'title': private_title}
    registered = propose(rig, plan, args)
    confirm_now(rig, plan, registered['invocation_id'], args=args)
    rig.runtime.close()
    db_bytes = (tmp_path / 'runtime' / 'runtime.db').read_bytes()
    assert private_title.encode('utf-8') not in db_bytes


def test_parser_takes_only_the_exact_token():
    assert parse_confirmation('XAC NHAN A1B2C3') == ('confirm', 'A1B2C3')
    assert parse_confirmation('xác nhận a1b2c3') == ('confirm', 'A1B2C3')
    assert parse_confirmation('huỷ') == ('cancel', '')
    assert parse_confirmation('ok em làm đi') == ('', '')
    assert parse_confirmation('xac nhan') == ('', '')


def test_confirmation_turn_in_main_calls_no_model():
    import main

    confirm_source = inspect.getsource(main._execute_write_confirmation)
    assert '_api_stream' not in confirm_source and 'single_tool_plan' not in confirm_source
    propose_source = inspect.getsource(main._execute_write_proposal)
    assert propose_source.count('single_tool_plan') == 1
    assert 'route_call' not in propose_source, 'the proposal turn must not call the tool'


# ---- chaos ----


def test_parallel_confirmations_write_exactly_once(tmp_path):
    """Chaos: many confirmations for the same intent arriving at once."""
    rig = build_rig(tmp_path)
    plan = admit(rig)
    registered = propose(rig, plan, EVENT_ARGS)
    invocation = rig.runtime.get_invocation(registered['invocation_id'])
    create_call = rig.routes['calendar_create']['call']

    async def stampede():
        attempts = [run_confirmed(rig, plan, invocation, create_call, EVENT_ARGS) for _ in range(8)]
        return await asyncio.gather(*attempts, return_exceptions=True)

    results = asyncio.run(stampede())
    winners = [r for r in results if isinstance(r, dict) and r.get('status') == 'SUCCEEDED']
    assert len(winners) == 1, results
    assert len(rig.calls) == 1, 'there must be zero duplicate writes'


def test_resubmitting_an_intent_keeps_one_ledger_row(tmp_path):
    """Chaos: the user hits send again and again with the same request."""
    rig = build_rig(tmp_path)
    plan = admit(rig)
    statuses = [propose(rig, plan, EVENT_ARGS)['status'] for _ in range(6)]
    assert statuses[0] == 'prepared' and set(statuses[1:]) == {'duplicate'}
    assert write_row_count(tmp_path) == 1
    assert not rig.calls


def test_expired_code_is_dead_and_frees_the_lock(tmp_path):
    settings = canary_settings()
    settings['context_runtime']['write_canary']['confirmation_ttl_seconds'] = 60
    rig = build_rig(tmp_path, settings)
    plan = admit(rig)
    registered = propose(rig, plan, EVENT_ARGS)
    with rig.runtime._lock:
        db = rig.runtime._conn()
        with db:
            db.execute(
                'UPDATE runtime_invocations SET expires_at=? WHERE id=?',
                (1.0, registered['invocation_id']),
            )
    assert rig.canary.pending_for(SESSION, confirmation_text(registered)).action != 'execute'
    rig.runtime.sweep_stale_writes(max_running_seconds=0)
    assert rig.runtime.get_invocation(registered['invocation_id'])['status'] == 'FAILED_FINAL'
    # With the lock gone a new intent can go ahead.
    assert propose(rig, plan, {**EVENT_ARGS, 'title': 'lần sau'})['status'] == 'prepared'
    assert not rig.calls


# ---- end to end through main.py ----


def test_two_turns_through_main_write_once(tmp_path, monkeypatch):
    """Goes through main.py's two real dispatch functions instead of calling the module directly."""
    import main

    rig = build_rig(tmp_path)
    plan = admit(rig)
    assert plan.action == 'propose'

    planner_log = []
    planner = planner_returning(
        EVENT_ARGS, model='llama-3.3', tokens_in=90, tokens_out=12, log=planner_log
    )

    async def fake_discover(mode, vault_root=None, **kwargs):
        return rig.routes and (list(rig.routes.keys()), rig.routes)

    wire_main(monkeypatch, main, rig, planner)
    monkeypatch.setattr(main.mcp_hub, 'discover_all', fake_discover)
    main._WRITE_PENDING_ARGS.clear()

    text, _model = asyncio.run(
        main._execute_write_proposal(
            plan, 'groq', 'secret', 'llama-3.3', 'off', RecordingSocket(), SESSION, rig.trace
        )
    )
    assert len(planner_log) == 1
    assert not rig.calls, 'the proposal turn must never call the tool'
    assert 'XAC NHAN' in text
    code = text.split('XAC NHAN ')[1].split()[0].strip()

    # A casual "ok" triggers nothing.
    assert rig.canary.pending_for(SESSION, 'ok em làm đi').action != 'execute'
    confirm_plan = rig.canary.pending_for(SESSION, f'xác nhận {code}')
    assert confirm_plan.action == 'execute'

    reply = asyncio.run(
        main._execute_write_confirmation(
            confirm_plan, RecordingSocket(), SESSION, rig.trace, rig.brain, 'groq', 'llama-3.3'
        )
    )
    assert len(rig.calls) == 1, 'the write runs exactly once'
    assert 'Đã thực hiện xong' in reply
    assert len(planner_log) == 1, 'the confirmation turn must not call the model'

    # Typing the code once more: nothing is pending any longer.
    assert rig.canary.pending_for(SESSION, f'XAC NHAN {code}').action != 'execute'
    assert len(rig.calls) == 1


# ---- approving with a button ----


def test_buttons_carry_the_code_in_their_label(tmp_path, monkeypatch):
    """A button sends its own LABEL, so the label must hold this intent's code.

    A bare "Xác nhận" label would make a click no safer than a typo, throwing away the safety
    property the code was chosen for.
    """
    import main

    rig = build_rig(tmp_path)
    plan = admit(rig)
    wire_main(monkeypatch, main, rig, planner_returning(EVENT_ARGS))
    main._WRITE_PENDING_ARGS.clear()

    text, _model = asyncio.run(
        main._execute_write_proposal(
            plan, 'groq', 'secret', 'm', 'off', RecordingSocket(), 'session-nut', rig.trace
        )
    )

    found = ASK_BLOCK.search(text)
    assert found, 'there must be a button block'
    ask = json.loads(found.group(1))
    labels = [option['label'] for option in ask['options']]
    assert any(label.startswith('Xác nhận ') for label in labels), labels
    assert 'Huỷ' in labels

    confirm_label = next(label for label in labels if label.startswith('Xác nhận '))
    # The chip shows at most 40 characters, so the label has to fit.
    assert len(confirm_label) <= 40

    # Clicking sends that exact label, which must trigger the pending intent.
    assert rig.canary.pending_for('session-nut', confirm_label).action == 'execute'
    # A loose "xác nhận" floating in a sentence still does not.
    assert rig.canary.pending_for('session-nut', 'ok xác nhận đi').action != 'execute'
    assert not rig.calls, 'the proposal turn still leaves the tool alone'


def test_button_block_removed_before_saving_the_turn():
    """The button block is for drawing, not for the self-learning corpus."""
    import main

    persist_source = inspect.getsource(main._persist_turn)
    assert 'NAOTA_ASK' in persist_source, 'the block must still be stripped before saving'


def test_typed_code_still_works_where_there_are_no_buttons(tmp_path):
    """Telegram has no buttons, so the typed sentence must keep working."""
    assert parse_confirmation('XAC NHAN A3F9K2') == ('confirm', 'A3F9K2')
    assert parse_confirmation('Xác nhận A3F9K2') == ('confirm', 'A3F9K2')
    assert parse_confirmation('xac nhan a3f9k2') == ('confirm', 'A3F9K2')
    assert parse_confirmation('đồng ý') == ('', '')
    assert parse_confirmation('ok') == ('', '')


SHORT_EVENT = {'calendar_id': 'primary', 'start': '2026-08-05T09:00', 'title': 'R'}


def test_missing_code_refuses_instead_of_showing_a_dead_button(tmp_path, monkeypatch):
    """Without a code there is no way to approve: the button would do nothing, and so would typing.

    Showing a proposal nobody can approve just invites a click into the void.
    """
    import main

    rig = build_rig(tmp_path)
    plan = admit(rig)
    original_register = rig.canary.register_proposal

    def register_dropping_code(*args, **kwargs):
        answer = dict(original_register(*args, **kwargs))
        answer['confirmation_code'] = ''  # as if the ledger came back without a code
        return answer

    wire_main(monkeypatch, main, rig, planner_returning(SHORT_EVENT))
    monkeypatch.setattr(rig.canary, 'register_proposal', register_dropping_code)
    main._WRITE_PENDING_ARGS.clear()

    text, _model = asyncio.run(
        main._execute_write_proposal(
            plan, 'groq', 'secret', 'm', 'off', RecordingSocket(), 'session-nomã', rig.trace
        )
    )

    assert 'NAOTA_ASK' not in text, 'no unclickable buttons may be shown'
    assert 'không tạo được mã duyệt' in text
    assert not rig.calls, 'and the tool is never touched'


def test_code_outlives_block_stripping_so_reload_still_works(tmp_path, monkeypatch):
    """After F5 the dashboard does NOT rebuild buttons from history.

    If the code lived only inside the button block, a reload would leave no way to approve. So it
    also has to sit in the plain text, which is why typed confirmation stays alongside the buttons.
    """
    import main

    rig = build_rig(tmp_path)
    plan = admit(rig)
    wire_main(monkeypatch, main, rig, planner_returning(SHORT_EVENT))
    main._WRITE_PENDING_ARGS.clear()

    text, _model = asyncio.run(
        main._execute_write_proposal(
            plan, 'groq', 'secret', 'm', 'off', SilentSocket(), 'session-f5', rig.trace
        )
    )

    found = ASK_BLOCK.search(text)
    code = json.loads(found.group(1))['options'][0]['label'].split()[-1]

    # The very same stripping the saved copy goes through.
    saved = re.sub(r'<!--\s*NAOTA_ASK:[\s\S]*?-->', '', text).strip()
    assert 'NAOTA_ASK' not in saved
    assert code in saved, 'the code must remain in the text, not only inside the button block'
    # And typing that sentence back still approves it.
    assert rig.canary.pending_for('session-f5', f'XAC NHAN {code}').action == 'execute'


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
