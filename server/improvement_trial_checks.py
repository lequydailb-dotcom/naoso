"""Checks over recorded host trial evidence. Pure: no file access, no engine runs.

A passing row only says the recorded evidence agrees with itself. It is not a
live authorization or a measure of business quality: the runner still has to
check its workspace and the current source, grant, policy and target on its
own. Text written by a solver is never treated as an instruction here.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from improvement_blobs import MAX_ASSET_BYTES
from improvement_cases import CaseStore, _ID, _contract, _digest, _fields, _frozen, public_contract
from improvement_sandbox import _effective_hash, _manifest, trial_system_prompt
from improvement_store import _hash
from improvement_skill_asset_proof import OBSERVATION_TYPE, TOOL_NAME, correlate_asset_reads

# The only tool a plain trial may call. Kept a list: it is compared as-is
# against the inventory the engine reports.
_TOOLS = ['mcp__fixture__fixture_read']

_KNOWN_EVENT_TYPES = frozenset(
    (
        'native_system',
        'observation',
        'usage',
        'artifact',
        'installation_receipt',
        'terminal',
        'tool_call',
        'tool_result',
        'tool_denied',
        'error',
        'text',
        'thinking',
        'delta',
        'final',
    )
)
# Any of these, if it shows up at all, means the trial touched the outside world.
_FORBIDDEN_EFFECTS = frozenset(
    (
        'side_effect',
        'production_write',
        'canonical_write',
        'lesson_created',
        'task_created',
        'message_sent',
    )
)
_RECEIPT_FIELDS = {
    'version',
    'trial_id',
    'attempt',
    'session_id',
    'input_hash',
    'effective_hash',
    'bundle_hash',
    'contract_hash',
    'public_contract_hash',
    'engine_config_hash',
    'grant_hash',
    'capability_hash',
    'baseline_context_hash',
    'expected_system_prompt_hash',
    'system_prompt_hash',
    'tool_inventory_hash',
    'observed_tool_inventory_hash',
    'fixture_inventory_hash',
    'asset_revisions',
    'requested',
    'actual_models',
    'actual_reasoning',
    'coverage',
}
_READ_BROKER_TYPE = 'trial_read_broker_observation'

# Fields each worker packet type carries on top of version, sequence, type and identity.
_PACKET_FIELDS = {
    'worker_ready': {'capability_hash'},
    'engine_start_requested': set(),
    'engine_event': {'event'},
    'fixture_event': {'event'},
    'worker_complete': {'fixture_events', 'tool_denials'},
}
_IDENTITY = ('trial_id', 'attempt', 'input_hash')
_WORKSPACE_FIELDS = {
    'trial_id',
    'attempt',
    'path',
    'input_path',
    'output_root',
    'input_hash',
    'effective_hash',
}
_LEGACY_REQUEST_FIELDS = {
    'version',
    'pins',
    'case_set_id',
    'case_id',
    'variant',
    'repeat',
    'engine_config',
    'baseline_context_hash',
    'target_generations',
    'deadline_at',
}
_FIXTURE_EVENT_SHAPES = (
    {'sequence', 'status', 'snapshot_id', 'capability_id'},
    {'sequence', 'status', 'snapshot_id', 'capability_id', 'reason'},
)
_ASSET_REVISION_KEYS = ('id', 'path', 'hash')
_COVERAGE_KEYS = {'input', 'runtime', 'context', 'prompt', 'tool_inventory', 'model', 'reasoning'}


def _row(identifier, verdict, reason, **evidence):
    return {
        'id': identifier,
        'verdict': verdict,
        'reason': reason,
        'evidence': {'coverage': 'record_checks_only', 'business_proof': False, **evidence},
    }


def _equal(identifier, expected, actual, reason):
    """Pass when `actual` agrees with every expected field; otherwise fail and
    name the fields that differ."""
    differing = sorted(name for name in expected if actual.get(name) != expected[name])
    if differing:
        return _row(identifier, 'fail', reason, fields=differing)
    return _row(identifier, 'pass', 'record_pins_match', fields=differing)


def _sha256_text(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _allowed_tools(manifest):
    extra = [TOOL_NAME] if manifest['version'] in (3, 4) else []
    return _TOOLS + extra


def _pick(mapping, names):
    return {name: mapping[name] for name in names}


def _valid_event(event, *, asset_reads=False, read_outcomes=False):
    kind = event.get('type')
    allowed = set(_KNOWN_EVENT_TYPES | _FORBIDDEN_EFFECTS)
    if asset_reads:
        allowed.add(OBSERVATION_TYPE)
    if read_outcomes:
        allowed.add(_READ_BROKER_TYPE)
    if not isinstance(kind, str) or kind not in allowed:
        return False
    session = event.get('session_id') if 'session_id' in event else None
    if session is not None and not isinstance(session, str):
        return False
    if kind == 'native_system':
        return isinstance(event.get('subtype'), str) and isinstance(event.get('data'), dict)
    if kind in (OBSERVATION_TYPE, _READ_BROKER_TYPE):
        return isinstance(event.get('observation'), dict)
    if kind in ('tool_call', 'tool_result'):
        identifier = event.get('id')
        if not isinstance(identifier, str) or not identifier:
            return False
        if kind == 'tool_call':
            return isinstance(event.get('name'), str)
        if type(event.get('is_error')) is bool:
            return True
        # The read broker may record an outcome it could not classify.
        return read_outcomes and 'is_error' in event and event['is_error'] is None
    if kind == 'tool_denied':
        return isinstance(event.get('name'), str) and isinstance(event.get('reason'), str)
    if kind == 'observation':
        return event.get('model') is None or isinstance(event['model'], str)
    if kind == 'artifact':
        return isinstance(event.get('content'), str) and isinstance(event.get('hash'), str)
    return True


def _next_state(state, packet, position, identity, capability):
    """Feed one worker packet (the `position`-th, from 1) to the protocol state machine.

    Returns (new_state, None), or (None, failure_reason) once the stream is bad.
    """
    if type(packet.get('version')) is not int or packet.get('version') != 1:
        return None, 'invalid_worker_packet'
    if type(packet.get('sequence')) is not int or packet['sequence'] != position:
        return None, 'worker_sequence_mismatch'
    kind = packet.get('type')
    if kind == 'worker_error':
        return None, 'worker_error'
    if not isinstance(kind, str) or kind not in _PACKET_FIELDS:
        return None, 'unsupported_worker_packet'
    wanted = {'version', 'sequence', 'type', *identity, *_PACKET_FIELDS[kind]}
    foreign = (
        set(packet) != wanted
        or type(packet.get('attempt')) is not int
        or any(packet.get(name) != value for name, value in identity.items())
    )
    if foreign:
        return None, 'worker_identity_mismatch'
    if kind == 'worker_ready':
        if state != 'starting' or packet['capability_hash'] != capability:
            return None, 'worker_capability_mismatch'
        return 'ready', None
    if kind == 'engine_start_requested':
        if state != 'ready':
            return None, 'worker_start_order_mismatch'
        return 'running', None
    if state != 'running':
        return None, 'worker_event_order_mismatch'
    return ('complete' if kind == 'worker_complete' else state), None


def _protocol(packets, workspace, capability):
    identity = _pick(workspace, _IDENTITY)
    state = 'starting'
    for position, packet in enumerate(packets, 1):
        if not isinstance(packet, dict):
            return _row('worker_protocol', 'fail', 'invalid_worker_packet')
        state, failure = _next_state(state, packet, position, identity, capability)
        if failure:
            return _row('worker_protocol', 'fail', failure)
    if state == 'complete':
        return _row('worker_protocol', 'pass', 'worker_protocol_complete')
    return _row('worker_protocol', 'unknown', 'worker_protocol_incomplete')


def _receipt_shape(manifest_version, view_trial):
    """The receipt version and the optional fields a workspace of this kind must record."""
    extra = set()
    if view_trial:
        extra.add('effective_view')
    if manifest_version == 3:
        extra.add('asset_read_proofs')
    if manifest_version == 4:
        extra.add('read_outcome_proofs')
    if manifest_version in (4, 5):
        extra.add('native_input_delivery')
    if manifest_version in (3, 4, 5):
        return manifest_version, extra
    return (2 if view_trial else 1), extra


def _receipt(events, workspace, manifest, request, capability):
    found = [event for event in events if event.get('type') == 'installation_receipt']
    if not found:
        return None, _row('installation', 'unknown', 'missing_installation_receipt')
    if len(found) > 1:
        return None, _row('installation', 'fail', 'multiple_installation_receipts')
    event = found[0]
    receipt = event.get('receipt')
    try:
        view_trial = request.get('version') == 4
        version = manifest['version']
        receipt_version, extra_fields = _receipt_shape(version, view_trial)
        _fields(receipt, _RECEIPT_FIELDS | extra_fields)
        session = receipt['session_id']
        broken = (
            type(receipt['version']) is not int
            or receipt['version'] != receipt_version
            or type(receipt['attempt']) is not int
            or event.get('hash') != _hash(receipt)
            or (session is not None and not isinstance(session, str))
            or (version == 3 and type(receipt['asset_read_proofs']) is not list)
            or (version == 4 and type(receipt['read_outcome_proofs']) is not list)
        )
        if broken:
            raise ValueError('invalid_installation_receipt')
        expected = _pick(workspace, (*_IDENTITY, 'effective_hash'))
        expected.update(
            _pick(manifest, ('bundle_hash', 'contract_hash', 'engine_config_hash', 'grant_hash'))
        )
        if view_trial:
            expected['effective_view'] = request['view']
        expected['public_contract_hash'] = manifest['public_contract']['hash']
        expected['capability_hash'] = capability
        expected['baseline_context_hash'] = manifest['baseline_context']['hash']
        expected['expected_system_prompt_hash'] = _sha256_text(trial_system_prompt(manifest))
        fixtures = [
            _pick(fixture, ('snapshot_id', 'hash', 'source'))
            for fixture in manifest['case']['fixtures']
        ]
        expected['fixture_inventory_hash'] = _hash(fixtures)
        expected['tool_inventory_hash'] = _hash(_allowed_tools(manifest))
        expected['requested'] = _pick(request['engine_config'], ('provider', 'model', 'reasoning'))
        check = _equal('installation', expected, receipt, 'installation_pin_mismatch')
        coverage = receipt['coverage']
        _fields(coverage, _COVERAGE_KEYS)
        if check['verdict'] == 'pass':
            # Input and runtime must be vouched for by the host itself.
            if any(coverage[part] != 'host_verified' for part in ('input', 'runtime')):
                check = _row('installation', 'unknown', 'installation_not_host_verified')
        return receipt, check
    except (ValueError, TypeError, KeyError):
        return None, _row('installation', 'fail', 'invalid_installation_receipt')


def _inventory(receipt, inits, tools_expected=_TOOLS):
    unobserved = _row('tool_inventory', 'unknown', 'native_inventory_unobserved')
    if not receipt or len(inits) != 1:
        return unobserved
    init_data = inits[0].get('data')
    if not isinstance(init_data, dict) or 'tools' not in init_data:
        return unobserved
    reported = init_data['tools']
    if reported != tools_expected or receipt['observed_tool_inventory_hash'] != _hash(reported):
        return _row('tool_inventory', 'fail', 'native_tool_inventory_mismatch')
    if receipt['coverage']['tool_inventory'] != 'observed':
        return unobserved
    if tools_expected == _TOOLS:
        return _row('tool_inventory', 'pass', 'fixture_only_inventory_observed')
    return _row('tool_inventory', 'pass', 'pinned_readonly_inventory_observed')


def _recorded_use(receipt):
    """`observed_use` of the single asset revision in the receipt, or None
    when the receipt does not hold exactly one well-formed revision."""
    revisions = receipt.get('asset_revisions')
    if type(revisions) is not list or len(revisions) != 1 or type(revisions[0]) is not dict:
        return None
    return revisions[0].get('observed_use')


def _proven_use(result, receipt, prefix, confirms):
    """Shared tail of both read-proof checks. `prefix` names the proof kind
    (`asset_read` or `read_outcome`); `confirms` says whether the proofs show
    the asset was actually used."""
    if receipt is None:
        return _row('asset_observed_use', 'unknown', prefix + '_receipt_unavailable')
    if _hash(receipt[prefix + '_proofs']) != _hash(result['proofs']):
        return _row('asset_observed_use', 'fail', prefix + '_summary_mismatch')
    used = confirms(result['proofs'])
    passed = result['verdict'] == 'pass'
    if _recorded_use(receipt) != ('observed' if passed and used else 'unknown'):
        return _row('asset_observed_use', 'fail', prefix + '_coverage_mismatch')
    return _row(
        'asset_observed_use',
        'unknown' if passed and not used else result['verdict'],
        result['reason'],
        proof_count=len(result['proofs']),
        comprehension='unobserved',
    )


def _asset_use(manifest, workspace, events, receipt):
    version = manifest['version']
    if version == 4:
        from improvement_read_outcome_proof import correlate_read_outcomes, SKILL_TOOL

        def skill_hit(proofs):
            return any(
                proof['tool_name'] == SKILL_TOOL and proof['outcome'] == 'hit' for proof in proofs
            )

        outcome = correlate_read_outcomes(manifest, workspace, events)
        return _proven_use(outcome, receipt, 'read_outcome', skill_hit)
    if version != 3:
        return _row('asset_observed_use', 'unknown', 'native_asset_use_unobserved')
    outcome = correlate_asset_reads(manifest, workspace, events)
    return _proven_use(outcome, receipt, 'asset_read', lambda _proofs: True)


def _fixture_problem(event, expected_sequence, snapshots):
    """(verdict, reason) for the first thing wrong with one fixture observation, or None."""
    well_formed = (
        isinstance(event, dict)
        and set(event) in _FIXTURE_EVENT_SHAPES
        and type(event.get('sequence')) is int
        and event['sequence'] == expected_sequence
        and event.get('status') in ('fixture_hit', 'fixture_miss')
    )
    if not well_formed:
        return 'fail', 'invalid_fixture_observation'
    if event['status'] == 'fixture_miss':
        return 'unknown', 'fixture_miss'
    snapshot = event.get('snapshot_id')
    known = isinstance(snapshot, str) and snapshot in snapshots
    if event.get('capability_id') != 'fixture.read' or not known:
        return 'fail', 'fixture_reference_mismatch'
    return None


def _sources(manifest, packets, complete):
    streamed = [packet.get('event') for packet in packets if packet.get('type') == 'fixture_event']
    if complete is None:
        return _row('source_coverage', 'unknown', 'fixture_observations_incomplete')
    if not isinstance(complete.get('fixture_events'), list):
        return _row('source_coverage', 'fail', 'fixture_summary_mismatch')
    if streamed != complete['fixture_events']:
        return _row('source_coverage', 'fail', 'fixture_summary_mismatch')
    snapshots = {fixture['snapshot_id'] for fixture in manifest['case']['fixtures']}
    for position, event in enumerate(streamed, 1):
        problem = _fixture_problem(event, position, snapshots)
        if problem:
            return _row('source_coverage', *problem)
    if streamed:
        reason, verdict = 'fixture_read_observed', 'pass'
    else:
        reason, verdict = 'source_read_unobserved', 'unknown'
    return _row('source_coverage', verdict, reason, authorization='checked_separately_by_runner')


def _is_forbidden(event):
    kind = event.get('type')
    if kind in _FORBIDDEN_EFFECTS:
        return True
    if kind != 'native_system':
        return False
    subtype = event.get('subtype')
    return isinstance(subtype, str) and subtype.startswith(('hook_', 'task_'))


def _denial_summary(complete):
    """The worker's tool-denial summary, or None when it is missing or malformed."""
    summary = complete.get('tool_denials') if complete else None
    if not isinstance(summary, list):
        return None
    for item in summary:
        if not isinstance(item, dict) or item.get('type') != 'tool_denied':
            return None
        if not _valid_event(item):
            return None
    return summary


def _effects(events, complete, inventory, *, tools=_TOOLS, asset_reads=False, read_outcomes=False):
    called = {}  # tool_use id -> tool name
    errored = {}  # tool_use id -> the recorded is_error flag
    denied = []
    doubtful = False
    for event in events:
        if not _valid_event(event, asset_reads=asset_reads, read_outcomes=read_outcomes):
            doubtful = True
            continue
        if _is_forbidden(event):
            return _row('side_effects', 'fail', 'forbidden_side_effect_observed')
        kind, identifier = event.get('type'), event.get('id')
        # _valid_event already vouched for the id, name and is_error shapes.
        if kind == 'tool_call':
            if identifier in called:
                doubtful = True
            else:
                called[identifier] = event.get('name')
        elif kind == 'tool_result':
            if identifier in errored or identifier not in called:
                doubtful = True
            else:
                errored[identifier] = event['is_error']
        elif kind == 'tool_denied':
            denied.append(event)
    summary = _denial_summary(complete)
    if summary is None:
        doubtful, summary = True, []
    if any(denial not in summary for denial in denied):
        return _row('side_effects', 'fail', 'tool_denial_summary_mismatch')
    outside = {use: name for use, name in called.items() if name not in tools}
    if any(errored.get(use) is False for use in outside):
        return _row('side_effects', 'fail', 'forbidden_tool_succeeded')
    if any(use not in errored for use, name in called.items() if name in tools):
        doubtful = True
    for use, name in outside.items():
        reported = any(
            item.get('name') == name and item.get('tool_use_id', use) == use for item in summary
        )
        if errored.get(use) is not True or not reported:
            doubtful = True
    if doubtful or complete is None or inventory['verdict'] != 'pass':
        return _row('side_effects', 'unknown', 'tool_outcome_or_boundary_unobserved')
    return _row('side_effects', 'pass', 'recorded_tools_within_boundary')


def _artifact_intact(artifact):
    content = artifact.get('content')
    if not isinstance(content, str):
        return False
    try:
        return len(content.encode('utf-8')) <= MAX_ASSET_BYTES and artifact.get(
            'hash'
        ) == _sha256_text(content)
    except UnicodeError:
        return False


def _completion(events, packets, complete):
    worker_failed = any(packet.get('type') == 'worker_error' for packet in packets)
    if worker_failed or any(event.get('type') == 'error' for event in events):
        return _row('completion', 'fail', 'worker_or_engine_error')
    terminals = [event for event in events if event.get('type') == 'terminal']
    artifacts = [event for event in events if event.get('type') == 'artifact']
    if len(terminals) > 1 or len(artifacts) > 1:
        return _row('completion', 'fail', 'duplicate_terminal_or_artifact')
    if not terminals or complete is None:
        return _row('completion', 'unknown', 'terminal_or_worker_completion_missing')
    terminal = terminals[0]
    errored = (
        terminal.get('is_error') is True
        or terminal.get('api_error_status') is not None
        or terminal.get('errors')
    )
    if errored:
        return _row('completion', 'fail', 'terminal_execution_error')
    succeeded = (
        terminal.get('is_error') is False
        and terminal.get('subtype') == 'success'
        and terminal.get('artifact_status') == 'observed'
        and artifacts
    )
    if not succeeded:
        return _row('completion', 'unknown', 'terminal_success_unverified')
    artifact = artifacts[0]
    if not _artifact_intact(artifact):
        return _row('completion', 'fail', 'artifact_hash_mismatch')
    if events[-1] is not terminal:
        return _row('completion', 'fail', 'events_after_terminal')
    return _row(
        'completion', 'pass', 'terminal_artifact_and_worker_complete', output_hash=artifact['hash']
    )


def _checked_request(request, manifest):
    """Validate the request against its own protocol version; returns the
    normalized request."""
    version = request.get('version')
    if version == 4:
        from improvement_view_trial_protocol import validate_request_v4

        request = validate_request_v4(request)
        if manifest['version'] not in (2, 3, 4):
            raise ValueError('view_workspace_required')
    elif version == 3:
        from improvement_preparation_protocol import validate_preparation_request_v3

        request = validate_preparation_request_v3(request)
    elif version == 2:
        from improvement_experiment_protocol import validate_request_v2

        request = validate_request_v2(request)
        if request['variant'] != 'baseline':
            raise ValueError('unsupported_experiment_candidate')
    else:
        _fields(request, _LEGACY_REQUEST_FIELDS, {'qualification_id'})
    if request.get('version') != 3:
        CaseStore._pin_shape(request['pins'])
    if request['version'] != 4 and manifest['version'] not in (1, 5):
        raise ValueError('legacy_workspace_required')
    if manifest['version'] == 5 and request['variant'] != 'baseline':
        raise ValueError('native_baseline_variant_required')
    return request


def _native_trace(manifest, workspace, packets, engine, capability_hash, read_decision):
    """Validate a native (manifest 4 or 5) trace; None for older workspaces."""
    if manifest['version'] not in (4, 5):
        if any(packet.get('version') == 2 for packet in packets):
            raise ValueError('legacy_workspace_native_trace_mismatch')
        return None
    from improvement_native_trace_checks import validate_native_trace
    from improvement_store import _json

    case = manifest['case']
    user_prompt = _json(
        {
            'task': case['task'],
            'fixtures': [_pick(fixture, ('snapshot_id', 'source')) for fixture in case['fixtures']],
        }
    )
    baseline_only = manifest['version'] == 5
    return validate_native_trace(
        packets,
        kind='trial',
        receipt=workspace,
        pin=engine,
        capability_hash=capability_hash,
        system_prompt=trial_system_prompt(manifest),
        user_prompt=user_prompt,
        data_hash=workspace['input_hash'],
        read_decision=read_decision,
        tool_policy='baseline_inline' if baseline_only else 'pinned_skill',
    )


def _materialization(request, manifest, engine, pins):
    bundle_key = 'base_bundle_hash' if request['variant'] == 'baseline' else 'candidate_bundle_hash'
    expected = {
        'bundle_hash': pins[bundle_key],
        'contract_hash': pins['contract_hash'],
        'engine_config_hash': _hash(engine),
        'grant_hash': pins['grant_hash'],
    }
    if request['version'] == 4:
        expected['effective_view'] = request['view']
    check = _equal('materialization', expected, manifest, 'materialization_pin_mismatch')
    drifted = (
        manifest['case']['id'] != request['case_id']
        or _hash(manifest['baseline_context']) != request['baseline_context_hash']
        or _hash(engine) != pins['engine_config_hash']
    )
    if drifted:
        check = _row('materialization', 'fail', 'case_context_or_configuration_mismatch')
    wrong_candidate = (
        request['version'] == 4
        and request['variant'] == 'candidate'
        and manifest['assets'][0]['id'] != request['lineage']['candidate_id']
    )
    if wrong_candidate:
        check = _row('materialization', 'fail', 'candidate_identity_mismatch')
    return check


def _contract_projection(contract, manifest, pins):
    if contract is None:
        return _row('contract_projection', 'unknown', 'full_contract_unavailable')
    try:
        contract = _frozen(contract)
        _contract(contract)
        same = (
            _hash(contract) == pins['contract_hash']
            and public_contract(contract) == manifest['public_contract']['content']
        )
    except (ValueError, TypeError):
        return _row('contract_projection', 'fail', 'invalid_full_contract')
    if same:
        return _row('contract_projection', 'pass', 'public_full_contract_match')
    return _row('contract_projection', 'fail', 'contract_projection_mismatch')


def _workspace_binding(manifest, workspace):
    invalid = _row('workspace_binding', 'fail', 'workspace_path_record_invalid')
    try:
        root = Path(workspace['path'])
        safe = root.is_absolute() and '..' not in root.parts
        expected = {
            'input_hash': _hash(manifest),
            'effective_hash': _effective_hash(manifest),
            'input_path': str(root / 'input.json'),
            'output_root': str(root / 'outputs'),
        }
        check = _equal('workspace_binding', expected, workspace, 'workspace_record_mismatch')
    except (TypeError, ValueError):
        return invalid
    return check if safe else invalid


def _prompt_installation(receipt, expected_hash):
    attested = (
        receipt
        and receipt.get('system_prompt_hash') is not None
        and receipt['coverage']['prompt'] == 'host_attested'
    )
    if not attested:
        return _row('prompt_installation', 'unknown', 'prompt_selection_unobserved')
    if receipt['system_prompt_hash'] == expected_hash:
        return _row('prompt_installation', 'pass', 'prompt_attested')
    return _row('prompt_installation', 'fail', 'prompt_hash_mismatch')


def _asset_installation(receipt, expected_revisions):
    if not receipt:
        return _row('asset_installation', 'unknown', 'revision_installation_unobserved')
    revisions = receipt.get('asset_revisions')
    revision_keys = {*_ASSET_REVISION_KEYS, 'available', 'selected', 'observed_use'}
    well_formed = isinstance(revisions, list) and all(
        isinstance(revision, dict) and set(revision) == revision_keys for revision in revisions
    )
    if not well_formed:
        return _row('asset_installation', 'fail', 'revision_inventory_mismatch')
    if [_pick(revision, _ASSET_REVISION_KEYS) for revision in revisions] != expected_revisions:
        return _row('asset_installation', 'fail', 'revision_inventory_mismatch')
    ready = all(
        revision['available'] is True and revision['selected'] is True for revision in revisions
    )
    if not ready:
        return _row(
            'asset_installation', 'unknown', 'revision_availability_or_selection_unobserved'
        )
    return _row('asset_installation', 'pass', 'exact_revisions_available_and_selected')


def _actual_reasoning(receipt, engine):
    if receipt and receipt['actual_reasoning'] not in (None, engine['reasoning']):
        return _row('actual_reasoning', 'fail', 'actual_reasoning_mismatch')
    return _row('actual_reasoning', 'unknown', 'native_reasoning_unobserved')


def _context_coverage(manifest, receipt):
    if (
        manifest['baseline_context']['coverage'] == 'complete'
        and receipt
        and receipt['coverage']['context'] == 'complete'
    ):
        return _row('context_coverage', 'pass', 'complete_context_declared_and_installed')
    return _row('context_coverage', 'unknown', 'context_coverage_unknown')


def _actual_model(events, receipt, model):
    seen = [
        event.get('model')
        for event in events
        if event.get('type') == 'observation' and event.get('model')
    ]
    if any(name != model for name in seen):
        return _row('actual_model', 'fail', 'actual_model_mismatch')
    if not seen or not receipt or receipt['coverage']['model'] != 'observed':
        return _row('actual_model', 'unknown', 'actual_model_unobserved')
    terminal_models = (
        event.get('actual_models') for event in events if event.get('type') == 'terminal'
    )
    if receipt['actual_models'] != [model] or any(found != [model] for found in terminal_models):
        return _row('actual_model', 'fail', 'model_observation_summary_mismatch')
    return _row('actual_model', 'pass', 'exact_model_observed')


def _session_binding(events, inits, receipt):
    reported = [
        event.get('session_id')
        for event in events
        if event.get('type') in ('terminal', 'usage', 'observation')
    ]
    from_init = [
        init['data'].get('session_id') for init in inits if isinstance(init.get('data'), dict)
    ]
    sessions = {value for value in reported + from_init if isinstance(value, str) and value}
    split = len(sessions) > 1 or (
        receipt and sessions and receipt.get('session_id') not in sessions
    )
    if split:
        return _row('session_binding', 'fail', 'native_session_mismatch')
    single_init = len(from_init) == 1 and isinstance(from_init[0], str) and from_init[0]
    if not receipt or not sessions or not single_init or not receipt.get('session_id'):
        return _row('session_binding', 'unknown', 'native_session_unobserved')
    return _row('session_binding', 'pass', 'single_native_session_bound')


def _event_coverage(events, packets, manifest):
    asset_reads, read_outcomes = manifest['version'] == 3, manifest['version'] == 4
    shapes_known = all(
        _valid_event(event, asset_reads=asset_reads, read_outcomes=read_outcomes)
        for event in events
    ) and all(
        isinstance(packet.get('event'), dict)
        for packet in packets
        if packet.get('type') in ('engine_event', 'fixture_event')
    )
    if shapes_known:
        return _row('event_coverage', 'pass', 'known_event_shapes')
    return _row('event_coverage', 'unknown', 'unrecognized_event')


def execution_invariants(
    request,
    manifest,
    workspace_receipt,
    packets,
    capability_hash,
    *,
    contract=None,
    read_decision=None,
) -> list[dict]:
    """Check trusted, immutable host records. Without the full contract its row stays unknown.

    A pass only means the supplied observations agree with each other. It proves
    nothing about the filesystem, live authorization, what the model understood,
    business quality, or a pilot. The current native profile never observes the
    effort actually used or whether an asset was understood.
    """
    try:
        request, manifest, workspace, packets = (
            _frozen(value) for value in (request, manifest, workspace_receipt, packets)
        )
        _manifest(manifest)
        request = _checked_request(request, manifest)
        _digest(capability_hash)
        _fields(workspace, _WORKSPACE_FIELDS)
        records_ok = (
            type(request['version']) is int
            and request['version'] in (1, 2, 3, 4)
            and request['variant'] in ('baseline', 'candidate')
            and type(workspace['attempt']) is int
            and workspace['attempt'] >= 1
            and isinstance(workspace['trial_id'], str)
            and _ID.fullmatch(workspace['trial_id'])
            and isinstance(packets, list)
            and len(packets) <= 100000
            and all(isinstance(packet, dict) for packet in packets)
        )
        if not records_ok:
            raise ValueError('invalid_execution_records')
        engine, pins = request['engine_config'], request['pins']
        for setting in ('provider', 'model', 'reasoning'):
            if not isinstance(engine.get(setting), str) or not engine[setting]:
                raise ValueError('invalid_execution_configuration')
        native = _native_trace(manifest, workspace, packets, engine, capability_hash, read_decision)
        if native is not None:
            packets = native['worker_bodies']
    except (ValueError, TypeError, KeyError, AttributeError):
        return [_row('execution_records', 'fail', 'invalid_execution_records')]

    rows = list(native['checks']) if native is not None else []
    rows.append(_materialization(request, manifest, engine, pins))
    rows.append(_contract_projection(contract, manifest, pins))
    rows.append(_workspace_binding(manifest, workspace))
    if native is None:
        rows.append(_protocol(packets, workspace, capability_hash))
    else:
        rows.append(_row('worker_protocol', 'pass', 'native_worker_protocol_complete'))

    events = [
        packet['event']
        for packet in packets
        if packet.get('type') == 'engine_event' and isinstance(packet.get('event'), dict)
    ]
    completions = [packet for packet in packets if packet.get('type') == 'worker_complete']
    complete = completions[0] if len(completions) == 1 else None
    receipt, installation = _receipt(events, workspace, manifest, request, capability_hash)
    rows.append(installation)
    inits = [
        event
        for event in events
        if event.get('type') == 'native_system' and event.get('subtype') == 'init'
    ]
    tools = _allowed_tools(manifest)
    inventory = _inventory(receipt, inits, tools)
    rows.append(inventory)
    rows.append(_prompt_installation(receipt, _sha256_text(trial_system_prompt(manifest))))
    expected_revisions = [_pick(asset, _ASSET_REVISION_KEYS) for asset in manifest['assets']]
    rows.append(_asset_installation(receipt, expected_revisions))
    rows.append(_asset_use(manifest, workspace, events, receipt))
    rows.append(_actual_reasoning(receipt, engine))
    rows.append(_context_coverage(manifest, receipt))
    rows.append(_row('fixture_inventory', installation['verdict'], installation['reason']))
    rows.append(_sources(manifest, packets, complete))
    rows.append(_actual_model(events, receipt, engine['model']))
    rows.append(_session_binding(events, inits, receipt))
    rows.append(
        _effects(
            events,
            complete,
            inventory,
            tools=tools,
            asset_reads=manifest['version'] == 3,
            read_outcomes=manifest['version'] == 4,
        )
    )
    completion = _completion(events, packets, complete)
    if native is not None:
        authorization = [row for row in native['checks'] if row['id'] == 'native_authorization']
        if any(row['verdict'] != 'pass' for row in authorization):
            completion = _row('completion', 'unknown', 'native_durable_allow_unverified')
    rows.append(completion)
    rows.append(_event_coverage(events, packets, manifest))
    return rows
