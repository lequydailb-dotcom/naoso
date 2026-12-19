"""Record checks over stored observation2 traces, for the owners of trial and operation results.

Only stored observations and durable decisions are joined here; no live peer or loaded page is
consulted. Acknowledging the accounting side is still the job of the existing attempt and call
owner. A consistent set of records is not a qualification, and proof of input delivery never
shows that the native process read the input, that the provider accepted it, or that anything
reasoned about or understood it.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys

from improvement_native_observation import observation_binding, validate_observation2
from improvement_native_protocol import _canonical, _parse, _fields, _digest
from improvement_store import _hash, _json

PURPOSES = ('adapter_version', 'auth_status', 'sdk_version', 'query')
# Windows creation flags of every native launch: CREATE_NO_WINDOW | CREATE_SUSPENDED |
# DEBUG_ONLY_THIS_PROCESS.
_FLAGS = 0x08000006

_LAUNCH_FIELDS = ('launch_nonce', 'worker_pid', 'worker_birth')
# Fields a dispatch and its image observation must agree on.
_SHARED_PROCESS_FIELDS = ('nonce', 'native_pid', 'native_birth')
_JOINED_DISPATCH_FIELDS = ('nonce', 'native_pid', 'native_birth', 'dispatch_hash')
_DECISION_KEYS = frozenset({'decision', 'durable_evidence_hash'})
_DECISION_VALUES = ('allow', 'deny')

_DISPATCH_KEYS = frozenset(
    {
        'version',
        'purpose',
        'basis',
        'argument_consistency',
        'environment_hash',
        'source_policy_hash',
    }
)
_ARGUMENT_KEYS = frozenset(
    {'version', 'argv_hash', 'command_line_hash', 'cwd_hash', 'creationflags'}
)
_QUERY_ARGUMENT_KEYS = _ARGUMENT_KEYS | {
    'verdict',
    'basis',
    'model',
    'reasoning',
    'prompt_hash',
    'tools',
    'tool_policy',
    'cli_path_hash',
    'settings_hash',
    'mcp_config_hash',
    'expected_hash',
    'coverage',
}
# CLI arguments of the three preflight probes, after the binary path.
_PROBE_ARGUMENTS = {
    'adapter_version': ('--version',),
    'auth_status': ('auth', 'status', '--json'),
    'sdk_version': ('-v',),
}
_QUERY_COVERAGE_UNKNOWN = ('os_boundary', 'image', 'provider_acceptance', 'internal_reasoning')
_WORKER_STREAM_EVENTS = ('engine_event', 'fixture_event', 'worker_complete')


def _sha(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _copy(value):
    return _parse(_canonical(value))


def _row(identifier, verdict, reason, **evidence):
    """One entry of the returned checks list; these are record checks, never business proof."""
    details = {'coverage': 'record_checks_only', 'business_proof': False}
    details.update(evidence)
    return {'id': identifier, 'verdict': verdict, 'reason': reason, 'evidence': details}


def _refuse():
    raise ValueError('invalid_native_execution_trace')


def _tool_policy_allowed(kind, tool_policy):
    if kind == 'trial':
        return tool_policy in ('pinned_skill', 'baseline_inline')
    return kind == 'operation' and tool_policy == 'fixture_only'


def _probe_expectation(purpose, pin, receipt):
    argv = [pin['cli_path'], *_PROBE_ARGUMENTS[purpose]]
    return {
        'version': 1,
        'argv_hash': _hash(argv),
        'command_line_hash': _sha(subprocess.list2cmdline(argv)),
        'cwd_hash': _sha(receipt['path']),
        'creationflags': _FLAGS,
    }


def _query_expectation(pin, receipt, system_prompt, tool_policy):
    with_skill = tool_policy == 'pinned_skill'
    tools = ['mcp__fixture__fixture_read']
    if with_skill:
        tools.append('mcp__skill__skill_asset_read')
    servers = ('fixture', 'skill') if with_skill else ('fixture',)
    policy = {'version': 2}
    for name in ('cli_path', 'model', 'reasoning'):
        policy[name] = pin[name]
    policy['prompt_hash'] = _sha(system_prompt)
    policy['cwd'] = receipt['path']
    policy['tools'] = tools
    policy['tool_policy'] = tool_policy
    expected = {'version': 2, 'verdict': 'pass', 'basis': 'query_argument_consistency'}
    for name in ('model', 'reasoning', 'prompt_hash', 'tools', 'tool_policy'):
        expected[name] = policy[name]
    expected['cli_path_hash'] = _sha(pin['cli_path'])
    expected['cwd_hash'] = _sha(receipt['path'])
    expected['expected_hash'] = _hash(policy)
    expected['creationflags'] = _FLAGS
    expected['settings_hash'] = _hash({'fastMode': False, 'disableAllHooks': True})
    expected['mcp_config_hash'] = _hash(
        {'mcpServers': {server: {'type': 'sdk', 'name': server} for server in servers}}
    )
    expected['coverage'] = dict.fromkeys(_QUERY_COVERAGE_UNKNOWN, 'unknown')
    return expected


def _check_dispatch(record, *, purpose, pin, receipt, system_prompt, tool_policy):
    """The dispatch record matches the arguments this purpose must have been launched with."""
    _fields(record, _DISPATCH_KEYS)
    header_ok = (
        type(record['version']) is int
        and record['version'] == 1
        and record['purpose'] == purpose
        and record['basis'] == 'native_argument_consistency'
    )
    if not header_ok:
        _refuse()
    _digest(record['environment_hash'])
    _digest(record['source_policy_hash'])
    if record['source_policy_hash'] != pin['profile_hash']:
        _refuse()
    arguments = record['argument_consistency']
    if purpose == 'query':
        _fields(arguments, _QUERY_ARGUMENT_KEYS)
        expected = _query_expectation(pin, receipt, system_prompt, tool_policy)
    else:
        _fields(arguments, _ARGUMENT_KEYS)
        expected = _probe_expectation(purpose, pin, receipt)
    for name, wanted in expected.items():
        if _json(arguments.get(name)) != _json(wanted):
            _refuse()
    _digest(arguments['argv_hash'])
    _digest(arguments['command_line_hash'])


def _join(binding, purpose, dispatch, image_packet):
    """The stored join of one dispatch with its image observation, image in wire form."""
    image = image_packet['body']
    wire = {'version': 2, 'sequence': image_packet['source_sequence']}
    for name in _LAUNCH_FIELDS:
        wire[name] = binding[name]
    wire.update(image)
    joined = {'version': 2}
    for name in _LAUNCH_FIELDS:
        joined[name] = binding[name]
    joined['purpose'] = purpose
    for name in _JOINED_DISPATCH_FIELDS:
        joined[name] = dispatch[name]
    joined['observation_hash'] = image['observation_hash']
    joined['dispatch'] = dispatch['dispatch']
    joined['image'] = wire
    return joined


def _same_process(dispatch, image):
    return all(dispatch[name] == image[name] for name in _SHARED_PROCESS_FIELDS)


def _checked_decision(answer):
    decision = _copy(answer)
    _fields(decision, _DECISION_KEYS)
    _digest(decision['durable_evidence_hash'])
    verdict = decision['decision']
    if type(verdict) is not str or verdict not in _DECISION_VALUES:
        _refuse()
    return decision


class _TraceWalk:
    """Ordering rules for one trace, fed packet by packet after grammar validation."""

    def __init__(self, *, pin, receipt, system_prompt, tool_policy, capability_hash):
        self.pin = pin
        self.receipt = receipt
        self.system_prompt = system_prompt
        self.tool_policy = tool_policy
        self.capability_hash = capability_hash
        self.images = {}
        self.dispatches = {}
        self.bodies = []
        self.sealed = False
        self.endpoints = False
        self.ready = False
        self.started = False
        self.completed = False
        self.drained = False
        self.environment = None
        self.source_policy = None

    def finished(self):
        flags = (self.sealed, self.endpoints, self.ready, self.started, self.completed)
        return all(flags) and self.drained

    def guardian(self, number, event, body, packet):
        if event == 'launch_offer':
            if number != 1 or body['root_image']['matches'] is not True:
                _refuse()
        elif event == 'stdio_sealed':
            if self.sealed:
                _refuse()
            self.sealed = True
        elif event == 'image_observed':
            self._image(body, packet)
        elif event == 'drained':
            if not self.completed or body['reason'] not in ('completed', 'host_stop'):
                _refuse()
            self.drained = True

    def _image(self, body, packet):
        purpose = body['purpose']
        comparison = body['comparison']
        if (
            not self.sealed
            or purpose in self.images
            or comparison['matches'] is not True
            or comparison['selected']['sha256'] != self.pin['cli_hash']
        ):
            _refuse()
        self.images[purpose] = packet

    def worker(self, event, body, packet):
        self.bodies.append(body)
        if not self.sealed or self.completed:
            _refuse()
        if event == 'endpoints_adopted':
            if self.endpoints or len(self.bodies) != 1:
                _refuse()
            self.endpoints = True
            return
        if not self.endpoints:
            _refuse()
        if event == 'dispatch_observed':
            self._dispatch(body, packet)
        elif event == 'worker_ready':
            self._ready(body)
        elif event == 'engine_start_requested':
            self._start()
        elif event in _WORKER_STREAM_EVENTS:
            if not self.started:
                _refuse()
            if event == 'worker_complete':
                self.completed = True
        else:
            _refuse()

    def _dispatch(self, body, packet):
        purpose = body['purpose']
        seen = len(self.dispatches)
        if seen >= len(PURPOSES) or purpose != PURPOSES[seen]:
            _refuse()
        record = body['dispatch']
        _check_dispatch(
            record,
            purpose=purpose,
            pin=self.pin,
            receipt=self.receipt,
            system_prompt=self.system_prompt,
            tool_policy=self.tool_policy,
        )
        if self.environment is None:
            self.environment = record['environment_hash']
            self.source_policy = record['source_policy_hash']
        # The query adds SDK variables, so only the preflight environments must match.
        environment_drift = purpose != 'query' and record['environment_hash'] != self.environment
        if environment_drift or record['source_policy_hash'] != self.source_policy:
            _refuse()
        self.dispatches[purpose] = packet

    def _ready(self, body):
        probes = PURPOSES[:2]
        if (
            self.ready
            or self.started
            or body['capability_hash'] != self.capability_hash
            or not set(probes) <= self.images.keys()
            or tuple(self.dispatches) != probes
        ):
            _refuse()
        self.ready = True

    def _start(self):
        if (
            not self.ready
            or self.started
            or tuple(self.dispatches) != PURPOSES
            or set(self.images) != set(PURPOSES)
        ):
            _refuse()
        self.started = True


def _installation_receipt_proof(bodies, kind):
    """The input-delivery proof carried by the single installation receipt, if there is one."""
    wanted = 'installation_receipt' if kind == 'trial' else 'operation_installation_receipt'
    receipts = [
        body['event'].get('receipt')
        for body in bodies
        if body['type'] == 'engine_event' and body['event'].get('type') == wanted
    ]
    if len(receipts) != 1 or type(receipts[0]) is not dict:
        return None
    return receipts[0].get('native_input_delivery')


def validate_native_trace(
    packets,
    *,
    kind,
    receipt,
    pin,
    capability_hash,
    system_prompt,
    user_prompt,
    data_hash,
    read_decision=None,
    tool_policy=None,
):
    """Check a complete raw V2 trace and return defensive copies of bodies, joins and checks.

    `read_decision(joined)` has to reread, on its own, the real durable M0 decision for this
    exact attempt scope; without it authorization stays UNKNOWN and never becomes an allow.
    Owners of results and products must insist that every returned decision allows, and must
    reread them inside the final publication transaction. Packets are never turned into the
    legacy envelope, and the global and per-source counters are checked separately. The query
    brings extra SDK environment keys, so only the three fixed preflight environment hashes
    have to match. Hashes cannot rebuild how the query was derived: the qualified parent must
    check its real frozen values before anything is persisted.
    """
    if tool_policy is None:
        tool_policy = 'pinned_skill' if kind == 'trial' else 'fixture_only'
    if (
        type(kind) is not str
        or type(tool_policy) is not str
        or not _tool_policy_allowed(kind, tool_policy)
    ):
        _refuse()
    if type(packets) is not list or not 1 <= len(packets) <= 100000:
        _refuse()
    _digest(capability_hash)
    _digest(data_hash)
    binding = observation_binding(packets[0], kind=kind, receipt=receipt)
    walk = _TraceWalk(
        pin=pin,
        receipt=receipt,
        system_prompt=system_prompt,
        tool_policy=tool_policy,
        capability_hash=capability_hash,
    )
    per_source = {'guardian': 0, 'worker': 0}
    for number, raw in enumerate(packets, 1):
        source = raw.get('source') if type(raw) is dict else None
        if source not in per_source:
            _refuse()
        per_source[source] += 1
        packet = validate_observation2(
            raw,
            binding=binding,
            expected_sequence=number,
            expected_source_sequence=per_source[source],
        )
        body = packet['body']
        event = body['type']
        if walk.drained:
            _refuse()
        if source == 'guardian':
            walk.guardian(number, event, body, packet)
        else:
            walk.worker(event, body, packet)
    if not walk.finished():
        _refuse()

    joins, decisions, incarnations = [], [], set()
    for purpose in PURPOSES:
        dispatch_packet, image_packet = walk.dispatches[purpose], walk.images[purpose]
        dispatch, image = dispatch_packet['body'], image_packet['body']
        if not _same_process(dispatch, image):
            _refuse()
        incarnation = image['native_pid'], image['native_birth']
        if incarnation in incarnations or image['native_pid'] == binding['worker_pid']:
            _refuse()
        incarnations.add(incarnation)
        joined = _join(binding, purpose, dispatch, image_packet)
        joins.append(joined)
        if read_decision is not None:
            decisions.append(_checked_decision(read_decision(_copy(joined))))

    if not decisions:
        authorization = 'unknown'
    elif all(entry['decision'] == 'allow' for entry in decisions):
        authorization = 'pass'
    else:
        authorization = 'fail'
    checks = [
        _row(
            'native_trace',
            'pass',
            'native_records_consistent',
            query_environment_relation='unknown',
            query_environment_required_basis='qualified_parent_frozen_environment_check',
        ),
        _row(
            'native_authorization',
            authorization,
            'durable_image_decisions_' + ('checked' if decisions else 'unread'),
        ),
    ]
    from improvement_native_qualifications import profile_qualification

    qualification = profile_qualification(pin, sys.platform)
    if qualification:
        verdict, reason = 'pass', 'qualified_source_record_consistency'
    else:
        verdict, reason = 'unknown', 'native_profile_unqualified'
    checks.append(
        _row(
            'native_qualification',
            verdict,
            reason,
            qualification_hash=qualification,
            loaded_pages='unknown',
            comprehension='unknown',
        )
    )

    proof = _installation_receipt_proof(walk.bodies, kind)
    if proof is not None:
        from improvement_native_profile import validate_input_delivery

        proof = validate_input_delivery(
            proof,
            kind=kind,
            identity=binding['identity'],
            data_hash=data_hash,
            user_prompt=user_prompt,
        )
        query = walk.dispatches['query']['body']
        same_query_process = (
            proof['native_pid'] == query['native_pid']
            and proof['native_birth'] == query['native_birth']
            and proof['dispatch_nonce'] == query['nonce']
            and proof['dispatch_hash'] == query['dispatch_hash']
        )
        if not same_query_process:
            _refuse()
    delivered = proof is not None
    checks.append(
        _row(
            'native_input_delivery',
            'pass' if delivered else 'unknown',
            'original_stream_write_consistency' if delivered else 'native_input_delivery_missing',
            native_read_ack='unknown',
            provider_acceptance='unknown',
            comprehension='unknown',
        )
    )
    return {
        'binding': _copy(binding),
        'worker_bodies': walk.bodies,
        'joins': joins,
        'decisions': decisions,
        'checks': checks,
    }


def require_durable_allow(result):
    """Publishing needs exactly four stored allows, each reread independently."""
    decisions = result['decisions']
    if len(decisions) == 4 and all(entry['decision'] == 'allow' for entry in decisions):
        return
    raise PermissionError('native_durable_allow_missing')


def validated_history(rows, decode, *, kind, receipt):
    """Decode a complete encrypted history and pass it through the strict history owner."""
    from improvement_observation_history import validate_history

    packets = [decode(row) for row in rows]
    in_order = all(
        not row['late'] and row['sequence'] == position for position, row in enumerate(rows, 1)
    )
    if not rows or not in_order:
        _refuse()
    decoded = {row['sequence']: packet for row, packet in zip(rows, packets)}
    validate_history(rows, lambda row: decoded[row['sequence']], kind=kind, receipt=receipt)
    return packets


def reread_native_decisions(packets, *, kind, receipt, read_decision):
    """Join an already authenticated, complete encrypted history again and reread decisions.

    The result owner first has to match its immutable published trace fingerprint. Raw
    prompts cannot be rebuilt once the workspace is gone; the semantic checks made at
    publication stay tied to that exact trace, while this pass authenticates the durable
    decisions themselves once more.
    """
    binding = observation_binding(packets[0], kind=kind, receipt=receipt)
    by_type = {'dispatch_observed': {}, 'image_observed': {}}
    for packet in packets:
        body = packet['body']
        if body['type'] not in ('dispatch_observed', 'image_observed'):
            continue
        table = by_type[body['type']]
        if body['purpose'] in table:
            _refuse()
        table[body['purpose']] = packet
    dispatches, images = by_type['dispatch_observed'], by_type['image_observed']
    if set(dispatches) != set(PURPOSES) or set(images) != set(PURPOSES):
        _refuse()
    decisions = []
    for purpose in PURPOSES:
        dispatch, image_packet = dispatches[purpose]['body'], images[purpose]
        if not _same_process(dispatch, image_packet['body']):
            _refuse()
        joined = _join(binding, purpose, dispatch, image_packet)
        decisions.append(_checked_decision(read_decision(joined)))
    require_durable_allow({'decisions': decisions})
    return decisions
