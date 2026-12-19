"""Host read outcomes pinned to one trial attempt; no SDK or native delivery, no guessing at errors."""

from __future__ import annotations

from json import loads as _loads
from secrets import token_hex
from threading import Lock

from improvement_sandbox import FixtureBroker, _frozen, _hash, _json, _manifest
from improvement_skill_asset_broker import SkillAssetBroker

_SKILL_TOOL = 'mcp__skill__skill_asset_read'
_FIXTURE_TOOL = 'mcp__fixture__fixture_read'
_READ_TOOLS = (_SKILL_TOOL, _FIXTURE_TOOL)
_JSON_SCALARS = (str, int, float, bool, type(None))
_FIXTURE_REQUEST_KEYS = {'snapshot_id', 'source_version'}
# Keys of the response that stay out of the stored observation.
_RESPONSE_ONLY = ('request_hash', 'outcome', 'result')
_MISS = {'status': 'read_miss', 'reason': 'read_miss'}
_BAD_ARGS = 'invalid_read_arguments'
_UNSERIALISABLE = (TypeError, ValueError, RecursionError)


def _check_json(item) -> None:
    """Raise ValueError for anything that is not plain JSON (exact types, string keys only)."""
    kind = type(item)
    if kind is dict and not all(type(key) is str for key in item):
        raise ValueError(_BAD_ARGS)
    if kind is dict or kind is list:
        nested = item.values() if kind is dict else item
        for member in nested:
            _check_json(member)
    elif kind not in _JSON_SCALARS:
        raise ValueError(_BAD_ARGS)


def _snapshot_request(value):
    """A frozen copy of the read arguments; Python-only values are refused, never converted."""
    try:
        _check_json(value)
        snapshot = _frozen(value)
    except _UNSERIALISABLE as problem:
        raise ValueError(_BAD_ARGS) from problem
    return snapshot


def _pin(manifest):
    """The validated manifest; only a plain dict is accepted."""
    if type(manifest) is dict:
        return _manifest(manifest)
    raise ValueError('invalid_read_manifest')


def _fixture_request(request):
    """The arguments and version handed to the fixture broker; a malformed request reads nothing."""
    well_formed = (
        type(request) is dict
        and set(request) == _FIXTURE_REQUEST_KEYS
        and all(type(part) is str for part in request.values())
    )
    if not well_formed:
        return {}, None
    return {'snapshot_id': request['snapshot_id']}, request['source_version']


class PinnedReadOutcomeBroker:
    """Wrap the real skill and fixture decisions in closed envelopes bound to one attempt.

    The manifest must be a fully validated, materialised manifest2/3/4 with the canonical
    input_hash, held to the same strict trial_id and attempt rules as SkillAssetBroker. A
    fixture_broker passed in must be a concrete FixtureBroker carrying exactly the pinned grant
    and fixture inventory. It stays a capability owned by the host: its authority is checked again
    before every read, and anyone else using it directly has to coordinate with this broker's
    lifetime.

    ``read(tool_name, args)`` accepts only mcp__skill__skill_asset_read and
    mcp__fixture__fixture_read; any other tool, or arguments that are not JSON, raise ValueError.
    Every valid JSON request to either tool produces one new envelope holding exactly version,
    observation_id, trial_id, attempt, input_hash, effective_view, tool_name, request_hash,
    outcome and result. A hit carries the underlying return untouched; a miss only the generic
    read_miss status and reason. A fixture request must hold exactly the strings snapshot_id and
    source_version; a malformed or foreign JSON request still goes down the underlying miss path.

    ``observations`` is a tuple of detached dictionaries with exactly version, observation_id,
    trial_id, attempt, input_hash, effective_view, tool_name, request, response_text and
    response_hash, stored inside as immutable canonical JSON strings. A later adapter has to emit
    ``_json(read(...))`` as it is for its response_text and hash to match. ``fixture_events`` is a
    tuple of defensive copies of the real fixture events, including events an injected broker
    recorded before it was bound here.

    One lock spans the underlying read and the append of the observation, so equal calls running
    at the same time still get distinct source sequences and response ids. Nothing here touches
    paths or connectors, or looks at or normalises native error flags. A host read envelope by
    itself proves neither native delivery nor actual use."""

    def __init__(self, manifest, *, trial_id, attempt, input_hash, fixture_broker=None):
        pinned = _pin(manifest)
        # SkillAssetBroker enforces v2/v3/v4 and the strict trial and hash binding as well.
        self._skill_broker = SkillAssetBroker(
            pinned, trial_id=trial_id, attempt=attempt, input_hash=input_hash
        )
        grant = pinned['grant_hash']
        inventory = pinned['case']['fixtures']
        self._grant_hash = grant
        self._fixtures_json = _json({entry['snapshot_id']: entry for entry in inventory})
        self._fixture_broker = (
            FixtureBroker(inventory, grant) if fixture_broker is None else fixture_broker
        )
        self._require_pinned_fixtures()
        binding = {
            'version': 1,
            'trial_id': trial_id,
            'attempt': attempt,
            'input_hash': input_hash,
            'effective_view': pinned['effective_view'],
        }
        self._binding_json = _json(binding)
        self._observations: list[str] = []
        self._observation_ids: set[str] = set()
        self._guard = Lock()

    def _require_pinned_fixtures(self):
        """Refuse a fixture broker that is not the exact pinned one."""
        source = self._fixture_broker
        genuine = (
            type(source) is FixtureBroker
            and source.grant_hash == self._grant_hash
            and _json(source.fixtures) == self._fixtures_json
        )
        if not genuine:
            raise ValueError('read_fixture_binding_mismatch')

    @property
    def observations(self):
        """Fresh copies of every host read envelope handed out so far."""
        with self._guard:
            stored = tuple(self._observations)
        return tuple(map(_loads, stored))

    @property
    def fixture_events(self):
        """The real fixture decisions, without handing out their mutable ledger."""
        with self._guard:
            events = _frozen(self._fixture_broker.events)
        return tuple(events)

    def _decide(self, tool_name, request):
        """The underlying answer and whether it was a hit."""
        if tool_name == _FIXTURE_TOOL:
            arguments, source_version = _fixture_request(request)
            answer = self._fixture_broker.read(
                'fixture.read', arguments, source_version, self._grant_hash
            )
            return answer, answer['status'] == 'fixture_hit'
        answer = self._skill_broker.read(request)
        return answer, answer['status'] == 'skill_asset_hit'

    def _fresh_id(self) -> str:
        candidate = token_hex(32)
        while candidate in self._observation_ids:
            candidate = token_hex(32)
        return candidate

    def read(self, tool_name, args) -> dict:
        """One exact host outcome for a JSON read, backed by an immutable history."""
        if type(tool_name) is not str or tool_name not in _READ_TOOLS:
            raise ValueError('unsupported_read_tool')
        snapshot = _snapshot_request(args)
        fingerprint = _hash(snapshot)
        with self._guard:
            self._require_pinned_fixtures()
            actual, hit = self._decide(tool_name, snapshot)
            observation_id = self._fresh_id()
            envelope = _loads(self._binding_json)
            envelope['observation_id'] = observation_id
            envelope['tool_name'] = tool_name
            envelope['request_hash'] = fingerprint
            envelope['outcome'] = 'hit' if hit else 'miss'
            envelope['result'] = actual if hit else dict(_MISS)
            record = {key: val for key, val in envelope.items() if key not in _RESPONSE_ONLY}
            record['request'] = snapshot
            record['response_text'] = _json(envelope)
            record['response_hash'] = _hash(envelope)
            self._observations.append(_json(record))
            self._observation_ids.add(observation_id)
        return _frozen(envelope)
