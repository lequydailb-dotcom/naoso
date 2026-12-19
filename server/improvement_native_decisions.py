"""Host decisions about native images, kept durably in the improvement event and blob stores.

What is checked here is that the joined record is internally consistent and that it persists
intact; native provenance is not proven. The trusted host callback is the one that must check the
current source and configuration and the real lease and generation inside the transaction it is
given. Nothing here turns on a caller or a production route, and an image decision never stands in
for the accounting ACK.
"""

from __future__ import annotations

import hashlib
import inspect
from contextlib import closing

import improvement_store as store_mod
from improvement_blobs import MAX_ASSET_BYTES, AssetUnavailable
from improvement_native_protocol import (
    MAX_PRIVATE_BYTES,
    _canonical,
    _digest,
    _fields,
    _parse,
    _uint,
)

_SCOPE_KINDS = ('trial', 'operation')
_PURPOSES = ('adapter_version', 'auth_status', 'sdk_version', 'query')
_VERDICTS = ('allow', 'deny')
_EVENT_KIND = 'native_image_decision'
_MAX_BLOBS = MAX_PRIVATE_BYTES // MAX_ASSET_BYTES

_JOINED_FIELDS = frozenset(
    {
        'version',
        'launch_nonce',
        'worker_pid',
        'worker_birth',
        'purpose',
        'nonce',
        'native_pid',
        'native_birth',
        'dispatch_hash',
        'observation_hash',
        'dispatch',
        'image',
    }
)
_DISPATCH_FIELDS = frozenset(
    {
        'version',
        'purpose',
        'basis',
        'argument_consistency',
        'environment_hash',
        'source_policy_hash',
    }
)
_RECORD_FIELDS = frozenset({'version', 'scope_hash', 'joined_hash', 'decision', 'blob_hashes'})
# Fields the observed image must repeat exactly, type included.
_IMAGE_ECHO = ('purpose', 'nonce', 'native_pid', 'native_birth', 'observation_hash')


def _bad_decision():
    return ValueError('invalid_native_decision')


def _bad_scope():
    return ValueError('invalid_native_attempt_scope')


def _authority_changed():
    return store_mod.ConflictError('native_decision_authority_changed')


def _is_exact(value, kind, expected) -> bool:
    """`value` has exactly type `kind` (no subclasses such as bool for int) and equals `expected`."""
    return type(value) is kind and value == expected


def attempt_scope(*, kind, brain_id, receipt, config_pin, capability_hash):
    """The lexical binding of an attempt, shared by the live writer and the historical reader."""
    from improvement_native_protocol import _identity, _text as _check_text, _tree as _check_tree

    if not (type(kind) is str and kind in _SCOPE_KINDS):
        raise _bad_scope()
    _check_text(brain_id, 1000)
    _digest(capability_hash)
    for tree in (receipt, config_pin):
        _check_tree(tree)
    if not (type(receipt) is dict and type(config_pin) is dict):
        raise _bad_scope()
    binding = {
        'version': 1,
        'kind': kind,
        'brain_id': brain_id,
        'identity': _identity(kind, receipt),
        'workspace_hash': store_mod._hash(receipt),
        'engine_config_hash': store_mod._hash(config_pin),
        'capability_hash': capability_hash,
    }
    return store_mod._hash(binding)


def _check_dispatch(dispatch, purpose) -> None:
    _fields(dispatch, _DISPATCH_FIELDS)
    well_formed = (
        _is_exact(dispatch['version'], int, 1)
        and dispatch['purpose'] == purpose
        and _is_exact(dispatch['basis'], str, 'native_argument_consistency')
        and type(dispatch['argument_consistency']) is dict
    )
    if not well_formed:
        raise _bad_decision()
    _digest(dispatch['environment_hash'])
    _digest(dispatch['source_policy_hash'])


def _check_image(image, joined) -> None:
    if not (type(image) is dict and image.get('type') == 'image_observed'):
        raise _bad_decision()
    # Run the image through the host's real control grammar and hash recipe. Consistent input on
    # its own still does not authenticate a peer, a launch or a native image.
    from improvement_native_transport import _control_json, _decode_guardian_control2

    _decode_guardian_control2(
        _control_json(image),
        launch_nonce=joined['launch_nonce'],
        expected_sequence=image.get('sequence'),
        invocations=[{'purpose': joined['purpose'], 'nonce': joined['nonce']}],
        worker_identity={
            'worker_pid': joined['worker_pid'],
            'worker_birth': joined['worker_birth'],
        },
    )
    for name in _IMAGE_ECHO:
        if not _is_exact(image[name], type(joined[name]), joined[name]):
            raise _bad_decision()


def _joined(value):
    """Validate a joined dispatch + image record; returns (parsed record, canonical bytes)."""
    encoded = _canonical(value)
    record = _parse(encoded)
    _fields(record, _JOINED_FIELDS)
    if not _is_exact(record['version'], int, 2):
        raise _bad_decision()
    for name in ('launch_nonce', 'nonce', 'dispatch_hash', 'observation_hash'):
        _digest(record[name])
    _uint(record['worker_pid'], 32)
    _uint(record['native_pid'], 32)
    _uint(record['worker_birth'])
    _uint(record['native_birth'])
    purpose = record['purpose']
    if type(purpose) is not str or purpose not in _PURPOSES:
        raise _bad_decision()
    if record['nonce'] == record['launch_nonce']:
        raise _bad_decision()
    _check_dispatch(record['dispatch'], purpose)
    if hashlib.sha256(_canonical(record['dispatch'])).hexdigest() != record['dispatch_hash']:
        raise _bad_decision()
    _check_image(record['image'], record)
    return record, encoded


def _decision(current, conn, joined):
    """Ask the host callback; any image that did not match is denied whatever it says."""
    verdict = current(conn, _parse(_canonical(joined)))
    if not (type(verdict) is str and verdict in _VERDICTS):
        if inspect.iscoroutine(verdict):
            verdict.close()
        raise ValueError('invalid_native_authority_decision')
    if joined['image']['comparison']['matches'] is True:
        return verdict
    return 'deny'


def _event_key(scope_hash, joined) -> str:
    return 'native-image:' + store_mod._hash(
        [scope_hash, joined['launch_nonce'], joined['purpose']]
    )


def _record_is_sound(record, scope_hash, joined_hash) -> bool:
    blob_hashes = record['blob_hashes']
    return (
        _is_exact(record['version'], int, 1)
        and record['scope_hash'] == scope_hash
        and record['joined_hash'] == joined_hash
        and type(record['decision']) is str
        and record['decision'] in _VERDICTS
        and type(blob_hashes) is list
        and 1 <= len(blob_hashes) <= _MAX_BLOBS
    )


def _verify_record(blobs, brain, record, scope_hash, joined_hash, raw) -> None:
    """Check a replayed record and that its blobs still hold exactly the joined bytes."""
    _fields(record, _RECORD_FIELDS)
    if not _record_is_sound(record, scope_hash, joined_hash):
        raise AssetUnavailable('native_decision_evidence_unavailable')

    def fetch(digest):
        _digest(digest)
        return blobs.read(brain, digest)

    stored = b''.join(fetch(digest) for digest in record['blob_hashes'])
    if stored != raw:
        raise AssetUnavailable('native_decision_evidence_mismatch')


def _requires_sync_callable(current) -> None:
    usable = callable(current) and not (
        inspect.iscoroutinefunction(current)
        or inspect.iscoroutinefunction(getattr(current, '__call__', None))
    )
    if not usable:
        raise ValueError('synchronous_native_authority_required')


def _outcome(decision: str, record: dict) -> dict:
    return {'decision': decision, 'durable_evidence_hash': store_mod._hash(record)}


def _split_blobs(raw: bytes) -> list:
    return [raw[start : start + MAX_ASSET_BYTES] for start in range(0, len(raw), MAX_ASSET_BYTES)]


class _Request:
    """One validated read or persist request: brain, joined record, its bytes and event key."""

    def __init__(self, principal, joined, scope_hash, before_join=None):
        self.brain = store_mod._brain(principal)
        _digest(scope_hash)
        if before_join is not None:
            before_join()
        self.joined, self.raw = _joined(joined)
        self.scope_hash = scope_hash
        self.joined_hash = hashlib.sha256(self.raw).hexdigest()
        self.lookup = {'scope_hash': scope_hash, 'joined_hash': self.joined_hash}
        self.key = _event_key(scope_hash, self.joined)

    def replay(self, assets, conn):
        return assets._replay(conn, self.brain, self.key, _EVENT_KIND, self.lookup)

    def verify(self, assets, record) -> None:
        _verify_record(
            assets.blobs, self.brain, record, self.scope_hash, self.joined_hash, self.raw
        )


class NativeImageDecisionStore:
    def __init__(self, assets):
        concrete = type(assets) is store_mod.ImprovementStore
        if not concrete:
            raise TypeError('concrete_improvement_store_required')
        self.assets = assets

    def _require_schema(self) -> None:
        if store_mod.has_schema(self.assets.store):
            return
        raise PermissionError('improvement_store_unavailable')

    def read(self, principal, joined, *, scope_hash, connection=None):
        """Read the exact historical evidence; this never authorises a current invocation.

        A result publisher passes its own final transaction connection, so the event check and the
        bytes check sit inside the same publication boundary. No live source, current callback,
        lease transition or native process is touched.
        """
        request = _Request(principal, joined, scope_hash)

        def load_from(conn):
            found = request.replay(self.assets, conn)
            if found is not None:
                request.verify(self.assets, found)
                return _outcome(found['decision'], found)
            raise PermissionError('native_decision_unavailable')

        if connection is None:
            self._require_schema()
            with closing(self.assets.store._conn()) as own_connection:
                return load_from(own_connection)
        return load_from(connection)

    def persist(self, principal, joined, *, scope_hash, current):
        request = _Request(
            principal, joined, scope_hash, before_join=lambda: _requires_sync_callable(current)
        )
        owner = self.assets
        self._require_schema()
        with owner.store._Tx(owner.store) as tx:
            verdict = _decision(current, tx, request.joined)
            record = request.replay(owner, tx)
            fresh = record is None
            if fresh:
                blob_hashes = [
                    owner.blobs.write(request.brain, part) for part in _split_blobs(request.raw)
                ]
                record = {
                    'version': 1,
                    **request.lookup,
                    'decision': verdict,
                    'blob_hashes': blob_hashes,
                }
            else:
                request.verify(owner, record)
                if record['decision'] != verdict:
                    raise _authority_changed()
            # Ask again at the end: the authority must not have changed inside the transaction.
            if _decision(current, tx, request.joined) != verdict:
                raise _authority_changed()
            if fresh:
                owner._event(tx, principal, request.key, _EVENT_KIND, request.lookup, record)
        return _outcome(verdict, record)
