"""Serve reads of one materialized trial skill from memory, making no claim of native use."""

import json
import secrets
import threading

from improvement_sandbox import _IDENTITY, _frozen, _hash, _json, _manifest

_SUPPORTED_VERSIONS = (2, 3, 4)
_MAX_ATTEMPT = 1_000_000
_REQUEST_KEYS = 4
_TOKEN_BYTES = 32
# What a hit records besides the binding: never the status line or the skill text itself.
_NOT_RECORDED = ('status', 'content')


def _miss() -> dict:
    return {'status': 'skill_asset_miss', 'reason': 'skill_asset_miss'}


def _valid_trial(trial_id, attempt) -> bool:
    if type(trial_id) is not str or not _IDENTITY.fullmatch(trial_id):
        return False
    return type(attempt) is int and 0 < attempt <= _MAX_ATTEMPT


def _all_text(request: dict) -> bool:
    return all(type(key) is str and type(value) is str for key, value in request.items())


def _pinned(manifest) -> dict:
    """The manifest frozen and validated as a whole (asset bytes, context, contract, fixtures and
    view structure), in one of the supported versions."""
    if type(manifest) is dict:
        frozen = _manifest(manifest)
    else:
        raise ValueError('invalid_skill_asset_manifest')
    if frozen['version'] not in _SUPPORTED_VERSIONS:
        raise ValueError('unsupported_skill_asset_manifest')
    return frozen


class SkillAssetBroker:
    """Serve only the selected skill of a validated v2/v3/v4 manifest, for one host attempt.

    ``read(args)`` takes a plain dictionary holding exactly the strings ``view_id``,
    ``view_hash``, ``asset_id`` and ``content_hash``. A hit returns a new dict with the status, an
    unguessable observation_id, trial_id, attempt, input_hash, the full effective_view, asset_id,
    content_hash and content. Any other request gets the same miss dict, which carries no content.

    ``observations`` returns a tuple of defensive dictionary snapshots, one per hit. Each holds
    that binding, the exact request, the canonical response_text, the SHA-256 of its raw UTF-8
    bytes as response_hash, and content_hash. A host adapter must emit ``_json(read(args))``
    unchanged for that response_text to join a later native ToolUse/ToolResult; this broker by
    itself never proves native observed use. History entries and the pinned asset are kept as
    immutable strings, so a caller changing what it received cannot alter earlier observations or
    later reads. No path, filesystem, connector, fallback or runtime SDK is ever consulted."""

    def __init__(self, manifest, *, trial_id, attempt, input_hash):
        if not _valid_trial(trial_id, attempt):
            raise ValueError('invalid_trial_attempt')
        frozen = _pinned(manifest)
        if not (type(input_hash) is str and input_hash == _hash(frozen)):
            raise ValueError('trial_input_hash_mismatch')
        skill = frozen['assets'][0]
        view = frozen['effective_view']
        selector = {
            'view_id': view['view_id'],
            'view_hash': view['view_hash'],
            'asset_id': skill['id'],
            'content_hash': skill['hash'],
        }
        self._expected_request = _json(selector)
        hit = {'status': 'skill_asset_hit', 'trial_id': trial_id, 'attempt': attempt}
        hit.update(input_hash=input_hash, effective_view=view, asset_id=skill['id'])
        hit.update(content_hash=skill['hash'], content=skill['content'])
        self._hit_template = _json(hit)
        self._history: list = []
        self._issued: set = set()
        self._guard = threading.Lock()

    @property
    def observations(self):
        """Detached snapshots of the successful reads, in the order they were recorded."""
        with self._guard:
            recorded = list(self._history)
        return tuple(map(json.loads, recorded))

    def _fresh_id(self) -> str:
        # Called with the lock held, so two reads can never share an id.
        while True:
            candidate = secrets.token_hex(_TOKEN_BYTES)
            if candidate not in self._issued:
                return candidate

    def read(self, args) -> dict:
        """The pinned asset for an exact request; anything else gets the content-free miss."""
        # A private copy, so the caller changing `args` later cannot reach the recorded request.
        request = dict(args) if type(args) is dict else None
        exact = request is not None and len(request) == _REQUEST_KEYS and _all_text(request)
        if not exact or _json(request) != self._expected_request:
            return _miss()
        response = json.loads(self._hit_template)
        with self._guard:
            observation_id = self._fresh_id()
            response['observation_id'] = observation_id
            entry = {key: response[key] for key in response if key not in _NOT_RECORDED}
            entry['request'] = request
            entry['response_text'] = _json(response)
            entry['response_hash'] = _hash(response)
            self._history.append(_json(entry))
            self._issued.add(observation_id)
        return _frozen(response)  # immutable, like everything the broker keeps
