"""Proof that a host read was delivered exactly through the native tool call, keeping the raw
optional error value as it was reported.

Nothing executes through this observation protocol yet. It does not replace the older receipt3
correlator, and wiring it into version4 integration or qualification is separate work."""

from __future__ import annotations

import json

from improvement_cases import _fields, _frozen
from improvement_sandbox import _IDENTITY, _manifest
from improvement_skill_asset_proof import _result_text
from improvement_store import _hash, _json

SKILL_TOOL = 'mcp__skill__skill_asset_read'  # native name of the skill asset reader
FIXTURE_TOOL = 'mcp__fixture__fixture_read'  # native name of the fixture reader
OBSERVATION_TYPE = 'trial_read_broker_observation'  # event type the host broker writes
# A tuple on purpose: membership tests on odd (unhashable) tool names must not raise.
_READ_TOOLS = (SKILL_TOOL, FIXTURE_TOOL)
_BINDING_KEYS = ('trial_id', 'attempt', 'input_hash', 'effective_view')
_OBSERVATION_FIELDS = {
    *_BINDING_KEYS,
    'version',
    'observation_id',
    'tool_name',
    'request',
    'response_text',
    'response_hash',
}
_RESPONSE_FIELDS = {
    *_BINDING_KEYS,
    'version',
    'observation_id',
    'tool_name',
    'request_hash',
    'outcome',
    'result',
}
_SKILL_FIELDS = {
    *_BINDING_KEYS,
    'status',
    'observation_id',
    'asset_id',
    'content_hash',
    'content',
}
_FIXTURE_FIELDS = {
    'sequence',
    'status',
    'snapshot_id',
    'capability_id',
    'content',
    'hash',
    'source',
}
_FIXTURE_COPIED = ('snapshot_id', 'content', 'hash', 'source')
_MISS = {'status': 'read_miss', 'reason': 'read_miss'}  # the only valid miss payload
_HEX = frozenset('0123456789abcdef')
_MAX_EVENTS = 100000
_MAX_ATTEMPT = 1_000_000
_BAD_EVIDENCE = (ValueError, TypeError, KeyError, UnicodeError, RecursionError)


class _Stop(Exception):
    """Carries a final verdict out of the nested checks."""

    def __init__(self, result: dict):
        super().__init__(result['reason'])
        self.result = result


def _verdict(verdict, reason, proofs=None):
    frozen_proofs = _frozen(proofs or [])
    return {'verdict': verdict, 'reason': reason, 'proofs': frozen_proofs}


def _halt(verdict: str, reason: str):
    raise _Stop(_verdict(verdict, reason))


def _same_json(left, right):
    # Comparing JSON keeps bool, int and float apart, which Python equality would merge.
    return _json(left) == _json(right)


def _reject(reason: str):
    """Evidence that contradicts the pinned inputs: counted as invalid evidence."""
    raise ValueError(reason)


def _matches(record: dict, expected: dict) -> bool:
    """Whether `record` holds exactly the expected values under the expected keys."""
    return _same_json({name: record[name] for name in expected}, expected)


def _is_nonce(value):
    """A 64-character lowercase hex string."""
    return type(value) is str and len(value) == 64 and set(value) <= _HEX


def _exact_int(value) -> bool:
    return type(value) is int


def _skill_read(asset, view, binding, request, result):
    """(hit, unique id, resource, content hash) for a skill asset read."""
    wanted = {
        'view_id': view['view_id'],
        'view_hash': view['view_hash'],
        'asset_id': asset['id'],
        'content_hash': asset['hash'],
    }
    hit = type(request) is dict and _same_json(request, wanted)
    pinned = {
        **binding,
        'status': 'skill_asset_hit',
        'asset_id': asset['id'],
        'content_hash': asset['hash'],
        'content': asset['content'],
    }
    if hit:
        _fields(result, _SKILL_FIELDS)
        if not (_is_nonce(result['observation_id']) and _matches(result, pinned)):
            _reject('pinned_skill_payload_mismatch')
        return True, ('skill', result['observation_id']), asset['id'], asset['hash']
    return False, None, None, None


def _fixture_read(manifest, request, result):
    """(hit, unique id, resource, content hash) for a fixture snapshot read."""
    well_formed = (
        type(request) is dict
        and set(request) == {'snapshot_id', 'source_version'}
        and all(type(value) is str for value in request.values())
    )
    by_snapshot = {item['snapshot_id']: item for item in manifest['case']['fixtures']}
    fixture = by_snapshot.get(request['snapshot_id']) if well_formed else None
    if not (fixture and request['source_version'] == fixture['source']['source_version']):
        return False, None, None, None
    _fields(result, _FIXTURE_FIELDS)
    pinned = {
        'status': 'fixture_hit',
        'capability_id': 'fixture.read',
        **{name: fixture[name] for name in _FIXTURE_COPIED},
    }
    step = result['sequence']
    if not _exact_int(step) or step < 1 or not _matches(result, pinned):
        _reject('pinned_fixture_payload_mismatch')
    return True, ('fixture', step), fixture['snapshot_id'], fixture['hash']


def _underlying(manifest, binding, tool, request, response):
    """Check the real underlying decision and payload against the pinned inputs; returns the
    read's unique identity, resource and content hash (all None for a miss)."""
    result = response['result']
    # The first asset and the view are looked up for either tool, so a manifest without them
    # fails the same way whichever tool was read.
    asset = manifest['assets'][0]
    view = manifest['effective_view']
    checked = (
        _skill_read(asset, view, binding, request, result)
        if tool == SKILL_TOOL
        else _fixture_read(manifest, request, result)
    )
    hit = checked[0]
    expected_outcome = 'hit' if hit else 'miss'
    if response['outcome'] != expected_outcome:
        _reject('pinned_read_decision_mismatch')
    if not hit and not _same_json(result, _MISS):
        _reject('invalid_read_miss_payload')
    return checked[1:]


def correlate_read_outcomes(manifest, workspace, events):
    """Correlate the new envelopes; absent telemetry is never filled in with None.

    The exact successful host bytes, delivered in the real native call and result, can prove a
    read even though the SDK reports its optional error as None. That is a stated derived basis,
    not an invented raw false flag or a claim of comprehension. A denial needs both the real host
    miss and an explicit native error."""
    try:
        pinned = _manifest(manifest)
        return _correlate(pinned, _frozen(workspace), _frozen(events))
    except _BAD_EVIDENCE:
        return _verdict('fail', 'invalid_read_outcome_evidence')


def _inputs_fit(manifest, workspace, events) -> bool:
    if type(workspace) is not dict:
        return False
    trial, attempt = workspace.get('trial_id'), workspace.get('attempt')
    return (
        type(trial) is str
        and bool(_IDENTITY.fullmatch(trial))
        and _exact_int(attempt)
        and 1 <= attempt <= _MAX_ATTEMPT
        and workspace.get('input_hash') == _hash(manifest)
        and type(events) is list
        and len(events) <= _MAX_EVENTS
        and all(type(event) is dict for event in events)
    )


def _session_of(events):
    """(index of the one init event, session id); halts when it is missing or ambiguous."""
    starts = [
        position
        for position, event in enumerate(events)
        if event.get('type') == 'native_system' and event.get('subtype') == 'init'
    ]
    if len(starts) != 1:
        _halt('fail' if starts else 'unknown', 'read_outcome_init_unavailable')
    details = events[starts[0]].get('data')
    session = details.get('session_id') if type(details) is dict else None
    if not (type(session) is str and session):
        _halt('unknown', 'read_outcome_session_unavailable')
    return starts[0], session


def _require_session(event, session) -> None:
    claimed = event.get('session_id')
    if claimed != session:
        _halt('unknown' if claimed is None else 'fail', 'read_outcome_session_mismatch')


class _Evidence:
    """Every host observation and native call or result found in the event stream."""

    def __init__(self, manifest, binding, session):
        self.manifest, self.binding, self.session = manifest, binding, session
        self.observations: dict = {}  # observation id -> (observation, response, resource, hash)
        self.by_text: dict = {}  # exact response text -> observation id
        self.calls: dict = {}  # tool use id -> (event index, event)
        self.results: dict = {}
        self.read_ids: set = set()  # underlying read identities already seen

    def add_native(self, position, event, table) -> None:
        tool_use_id = event.get('id')
        if not (type(tool_use_id) is str and tool_use_id) or tool_use_id in table:
            _halt('fail', 'duplicate_or_invalid_native_read_identity')
        table[tool_use_id] = (position, event)

    def add_observation(self, event) -> None:
        _require_session(event, self.session)
        record = event.get('observation')
        _fields(record, _OBSERVATION_FIELDS)
        observed_id = record['observation_id']
        tool = record['tool_name']
        bound = (
            _exact_int(record['version'])
            and record['version'] == 1
            and _is_nonce(observed_id)
            and observed_id not in self.observations
            and type(tool) is str
            and tool in _READ_TOOLS
            and _matches(record, self.binding)
        )
        if not bound:
            _halt('fail', 'invalid_host_read_binding')
        reply_text = record['response_text']
        if type(reply_text) is not str:
            _halt('fail', 'invalid_host_read_response')
        reply = json.loads(reply_text)
        _fields(reply, _RESPONSE_FIELDS)
        consistent = (
            _exact_int(reply['version'])
            and reply['version'] == 1
            and reply['observation_id'] == observed_id
            and reply['tool_name'] == tool
            and _matches(reply, self.binding)
            and reply['request_hash'] == _hash(record['request'])
            and _json(reply) == reply_text
            and _hash(reply) == record['response_hash']
            and reply_text not in self.by_text
        )
        if not consistent:
            _halt('fail', 'host_read_response_mismatch')
        unique, resource, content_hash = _underlying(
            self.manifest, self.binding, tool, record['request'], reply
        )
        if unique is not None and unique in self.read_ids:
            _halt('fail', 'underlying_read_identity_replayed')
        # A miss adds None, which no later check looks at.
        self.read_ids.add(unique)
        self.observations[observed_id] = (record, reply, resource, content_hash)
        self.by_text[reply_text] = observed_id

    def collect(self, events) -> None:
        natives = {'tool_call': self.calls, 'tool_result': self.results}
        for position, event in enumerate(events):
            event_type = event.get('type')
            if event_type in ('tool_call', 'tool_result'):
                self.add_native(position, event, natives[event_type])
            elif event_type == OBSERVATION_TYPE:
                self.add_observation(event)

    def check_results(self) -> None:
        for identifier, (_position, result) in self.results.items():
            if identifier not in self.calls:
                _halt('fail', 'orphan_native_read_result')
            delivered = _result_text(result.get('content'))
            wrong_tool = self.calls[identifier][1].get('name') not in _READ_TOOLS
            if delivered in self.by_text and wrong_tool:
                _halt('fail', 'host_read_response_wrong_tool')


def _error_basis(outcome: str, native_flag) -> str:
    """Why the native error value agrees with the host outcome; halts when it does not."""
    if outcome == 'hit':
        if native_flag is True:
            _halt('fail', 'native_error_contradicts_host_success')
        return 'exact_host_success_and_native_delivery'
    if native_flag is False:
        _halt('fail', 'native_success_contradicts_host_denial')
    if native_flag is None:
        _halt('unknown', 'native_denial_error_unobserved')
    return 'exact_host_denial_and_native_error'


def _optional_bool(value) -> bool:
    return value is None or type(value) is bool


def _prove(evidence: _Evidence, start: int, identifier: str, call_entry, used: set) -> dict:
    """The proof for one native read call, matched to exactly one host observation."""
    call_index, call = call_entry
    if identifier not in evidence.results:
        _halt('unknown', 'native_read_result_missing')
    result_index, result = evidence.results[identifier]
    if not start < call_index < result_index:
        _halt('fail', 'native_read_order_mismatch')
    _require_session(call, evidence.session)
    _require_session(result, evidence.session)
    delivered = _result_text(result.get('content'))
    matched = None if delivered is None else evidence.by_text.get(delivered)
    if matched is None:
        _halt('unknown', 'native_read_response_unmatched')
    if matched in used:
        _halt('fail', 'native_read_response_replayed')
    observation, response, resource, content_hash = evidence.observations[matched]
    same_request = call.get('name') == observation['tool_name'] and _same_json(
        call.get('input'), observation['request']
    )
    if not same_request:
        _halt('fail', 'native_read_request_mismatch')
    if not ('is_error' in result and 'native_is_error' in result):
        _halt('unknown', 'native_read_error_field_absent')
    sdk_flag = result['is_error']
    native_flag = result['native_is_error']
    if not (
        _optional_bool(sdk_flag)
        and _optional_bool(native_flag)
        and _same_json(sdk_flag, native_flag)
    ):
        _halt('fail', 'native_read_error_fields_invalid')
    basis = _error_basis(response['outcome'], native_flag)
    used.add(matched)
    return {
        'version': 1,
        **evidence.binding,
        'tool_name': call['name'],
        'tool_use_id': identifier,
        'session_id': evidence.session,
        'observation_id': matched,
        'request_hash': response['request_hash'],
        'response_hash': observation['response_hash'],
        'outcome': response['outcome'],
        'basis': basis,
        'native_error_value': native_flag,
        'resource_id': resource,
        'content_hash': content_hash,
    }


def _correlate(pinned, workspace, events):
    try:
        return _verdict_for(pinned, workspace, events)
    except _Stop as stop:
        return stop.result


def _verdict_for(pinned, workspace, events):
    if pinned['version'] not in (2, 3, 4):
        return _verdict('unknown', 'read_outcome_protocol_unavailable')
    if not _inputs_fit(pinned, workspace, events):
        return _verdict('fail', 'read_outcome_input_mismatch')
    start, session = _session_of(events)
    binding = {
        **{name: workspace[name] for name in ('trial_id', 'attempt', 'input_hash')},
        'effective_view': pinned['effective_view'],
    }
    evidence = _Evidence(pinned, binding, session)
    evidence.collect(events)
    evidence.check_results()
    reads = [
        (identifier, entry)
        for identifier, entry in evidence.calls.items()
        if entry[1].get('name') in _READ_TOOLS
    ]
    if not (reads and evidence.observations):
        return _verdict('unknown', 'host_or_native_read_unobserved')
    used: set = set()
    proofs = [_prove(evidence, start, identifier, entry, used) for identifier, entry in reads]
    if used != set(evidence.observations):
        return _verdict('unknown', 'host_read_without_native_delivery')
    return _verdict('pass', 'exact_pinned_read_outcomes_observed', proofs)
