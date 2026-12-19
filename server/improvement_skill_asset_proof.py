"""Matches immutable broker returns against the native skill-tool records; pure, no I/O.

All it proves is that a read was observed. Authorization, the native image and configuration,
tool isolation and whether the business answer is right are checked elsewhere.
"""

from __future__ import annotations

import json
import re

from improvement_cases import _fields, _frozen
from improvement_sandbox import _manifest
from improvement_store import _hash, _json

TOOL_NAME = 'mcp__skill__skill_asset_read'
OBSERVATION_TYPE = 'skill_asset_broker_observation'
_OBSERVATION_FIELDS = {
    'observation_id',
    'trial_id',
    'attempt',
    'input_hash',
    'effective_view',
    'asset_id',
    'content_hash',
    'request',
    'response_text',
    'response_hash',
}
_RESPONSE_FIELDS = {
    'status',
    'observation_id',
    'trial_id',
    'attempt',
    'input_hash',
    'effective_view',
    'asset_id',
    'content_hash',
    'content',
}
_OBSERVATION_ID = re.compile('[0-9a-f]{64}')


class _Decided(Exception):
    """Ends the walk early with a verdict; never escapes this module."""

    def __init__(self, verdict, reason):
        super().__init__(reason)
        self.verdict = verdict
        self.reason = reason


def _out(verdict, reason, proofs=None):
    return {'verdict': verdict, 'reason': reason, 'proofs': _frozen(proofs or [])}


def _result_text(content):
    """The text of a tool result: a plain string, or a single text block; otherwise None."""
    if type(content) is str:
        return content
    if type(content) is not list or len(content) != 1:
        return None
    block = content[0]
    if type(block) is not dict or set(block) != {'type', 'text'}:
        return None
    if block['type'] != 'text' or type(block['text']) is not str:
        return None
    return block['text']


def correlate_asset_reads(manifest, workspace, events):
    """Work out the exact native reads from the raw records, with no timing or FIFO pairing.

    A broker observation alone, or a receipt summary, can never pass. Every unpredictable
    response has to meet exactly one completed native tool call and result in the single
    initialised session, with the exact input, the emitted response text and the host pins.
    Native error telemetry that is optional or missing stays unknown here.
    """
    try:
        return _correlate(_manifest(manifest), _frozen(workspace), _frozen(events))
    except (ValueError, TypeError, KeyError, UnicodeError):
        return _out('fail', 'invalid_asset_read_evidence')


def _session_check(event, session):
    # A record from another session fails; one that names no session is merely unknown.
    claimed = event.get('session_id')
    if claimed != session:
        raise _Decided('unknown' if claimed is None else 'fail', 'asset_read_session_mismatch')


def _bound_input(manifest, workspace, events) -> bool:
    if type(workspace) is not dict:
        return False
    if type(workspace.get('trial_id')) is not str:
        return False
    attempt = workspace.get('attempt')
    if type(attempt) is not int or workspace['attempt'] < 1:
        return False
    if workspace.get('input_hash') != _hash(manifest):
        return False
    return type(events) is list and all(type(event) is dict for event in events)


def _initialised_session(events):
    starts = [
        (position, event)
        for position, event in enumerate(events)
        if event.get('type') == 'native_system' and event.get('subtype') == 'init'
    ]
    if len(starts) != 1:
        raise _Decided('fail' if starts else 'unknown', 'asset_read_session_init_unavailable')
    position, start = starts[0]
    data = start.get('data')
    session = data.get('session_id') if type(data) is dict else None
    if type(session) is not str or not session:
        raise _Decided('unknown', 'asset_read_session_unobserved')
    return position, session


def _accept_observation(observation, binding, request, asset, known):
    _fields(observation, _OBSERVATION_FIELDS)
    marker = observation['observation_id']
    well_formed = type(marker) is str and _OBSERVATION_ID.fullmatch(marker) is not None
    if not well_formed or marker in known or type(observation['attempt']) is not int:
        raise _Decided('fail', 'duplicate_or_invalid_broker_identity')
    if any(observation.get(name) != value for name, value in binding.items()):
        raise _Decided('fail', 'broker_asset_binding_mismatch')
    if observation['request'] != request:
        raise _Decided('fail', 'broker_asset_binding_mismatch')
    text = observation['response_text']
    if type(text) is not str:
        raise _Decided('fail', 'invalid_broker_response')
    response = json.loads(text)
    _fields(response, _RESPONSE_FIELDS)
    faithful = (
        type(response['attempt']) is int
        and response['status'] == 'skill_asset_hit'
        and response['observation_id'] == marker
        and response['content'] == asset['content']
        and all(response.get(name) == value for name, value in binding.items())
        and _json(response) == text
        and _hash(response) == observation['response_hash']
    )
    if not faithful:
        raise _Decided('fail', 'broker_response_mismatch')
    return marker, text


def _walk(events, session, binding, request, asset):
    """Index tool calls, tool results and broker observations, validating as it goes."""
    observations, by_text, calls, results = {}, {}, {}, {}
    for position, event in enumerate(events):
        kind = event.get('type')
        if kind == 'tool_call' or kind == 'tool_result':
            ledger = calls if kind == 'tool_call' else results
            use_id = event.get('id')
            if type(use_id) is not str or not use_id or use_id in ledger:
                raise _Decided('fail', 'duplicate_or_invalid_native_tool_identity')
            ledger[use_id] = (position, event)
            continue
        if kind != OBSERVATION_TYPE:
            continue
        _session_check(event, session)
        observation = event.get('observation')
        marker, text = _accept_observation(observation, binding, request, asset, observations)
        if text in by_text:
            raise _Decided('fail', 'ambiguous_broker_response')
        observations[marker] = observation
        by_text[text] = marker
    return observations, by_text, calls, results


def _check_results(calls, results, by_text):
    for use_id, (_, result) in results.items():
        if use_id not in calls:
            raise _Decided('fail', 'orphan_native_tool_result')
        if (
            _result_text(result.get('content')) in by_text
            and calls[use_id][1].get('name') != TOOL_NAME
        ):
            raise _Decided('fail', 'native_asset_response_wrong_tool')


def _error_flags(result):
    if result.get('is_error') is True or result.get('native_is_error') is True:
        raise _Decided('fail', 'native_asset_read_error')
    if result.get('is_error') is not False or result.get('native_is_error') is not False:
        raise _Decided('unknown', 'native_asset_error_telemetry_unobserved')


def _correlate(manifest, workspace, events):
    try:
        return _decide(manifest, workspace, events)
    except _Decided as decided:
        return _out(decided.verdict, decided.reason)


def _decide(manifest, workspace, events):
    if manifest['version'] not in (2, 3):
        raise _Decided('unknown', 'legacy_asset_use_unobserved')
    if not _bound_input(manifest, workspace, events):
        raise _Decided('fail', 'asset_read_input_binding_mismatch')
    start_position, session = _initialised_session(events)
    asset = manifest['assets'][0]
    view = manifest['effective_view']
    request = dict(
        view_id=view['view_id'],
        view_hash=view['view_hash'],
        asset_id=asset['id'],
        content_hash=asset['hash'],
    )
    binding = {name: workspace[name] for name in ('trial_id', 'attempt', 'input_hash')}
    binding.update(effective_view=view, asset_id=asset['id'], content_hash=asset['hash'])
    observations, by_text, calls, results = _walk(events, session, binding, request, asset)
    _check_results(calls, results, by_text)
    asset_calls = [
        (use_id, entry) for use_id, entry in calls.items() if entry[1].get('name') == TOOL_NAME
    ]
    if not asset_calls or not observations:
        raise _Decided('unknown', 'native_asset_read_unobserved')
    matched = set()
    proofs = []
    for use_id, (call_position, call) in asset_calls:
        if use_id not in results:
            raise _Decided('unknown', 'native_asset_result_missing')
        result_position, result = results[use_id]
        if not start_position < call_position < result_position:
            raise _Decided('fail', 'native_asset_read_order_mismatch')
        _session_check(call, session)
        _session_check(result, session)
        if call.get('input') != request:
            raise _Decided('fail', 'native_asset_request_mismatch')
        _error_flags(result)
        text = _result_text(result.get('content'))
        marker = None if text is None else by_text.get(text)
        if marker is None:
            raise _Decided('unknown', 'native_asset_response_unmatched')
        if marker in matched:
            raise _Decided('fail', 'native_asset_response_replayed')
        matched.add(marker)
        proof = dict(binding)
        proof.update(
            effective_view=_frozen(view),
            observation_id=marker,
            tool_use_id=use_id,
            session_id=session,
            request_hash=_hash(request),
            response_hash=observations[marker]['response_hash'],
        )
        proofs.append(proof)
    if matched != set(observations):
        raise _Decided('unknown', 'broker_read_without_native_result')
    return _out('pass', 'exact_immutable_native_asset_read', proofs)
