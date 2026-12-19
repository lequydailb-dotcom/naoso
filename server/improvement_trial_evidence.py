"""Trial observations: worker packets stored encrypted and never changed once written, kept next to
the call and trial records they belong to."""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from contextlib import closing

import improvement_cases as IC
import improvement_store as IM
from improvement_blobs import MAX_ASSET_BYTES, AssetUnavailable
from improvement_observation_history import (
    candidate,
    is_observation2,
    reject_v2_history,
    validate_history,
)

MAX_PACKET_BYTES = 8 * 1024 * 1024

# Fields each legacy worker packet kind carries on top of the common ones.
_KIND_FIELDS = {
    'worker_ready': {'capability_hash'},
    'engine_start_requested': set(),
    'engine_event': {'event'},
    'fixture_event': {'event'},
    'worker_complete': {'fixture_events', 'tool_denials'},
}
_COMMON_FIELDS = ('version', 'sequence', 'type', 'trial_id', 'attempt', 'input_hash')
_ERROR_FIELDS = {'version', 'sequence', 'type', 'reason', 'error_type'}
# Statuses after which an attempt only accepts late observations.
_SETTLED = frozenset({'completed', 'failed', 'unknown', 'interrupted', 'cancelled', 'not_run'})
_WRITABLE = frozenset({'prepared', 'running'})

_TABLE = 'improvement_trial_observations'
_ONE_OBSERVATION = (
    f'SELECT * FROM {_TABLE} WHERE trial_id=? AND brain_id=? AND attempt=? AND sequence=?'
)
_ATTEMPT_HISTORY = (
    f'SELECT * FROM {_TABLE} WHERE trial_id=? AND brain_id=? AND attempt=? ORDER BY sequence'
)
_SAME_SEQUENCE = f'SELECT * FROM {_TABLE} WHERE trial_id=? AND attempt=? AND sequence=?'
_HAS_COMPLETION = (
    f"SELECT 1 FROM {_TABLE} WHERE trial_id=? AND attempt=? AND kind='worker_complete' LIMIT 1"
)
_HIGHEST_SEQUENCE = f'SELECT COALESCE(MAX(sequence),0) FROM {_TABLE} WHERE trial_id=? AND attempt=?'
_STORE = f'INSERT INTO {_TABLE} VALUES(?,?,?,?,?,?,?,?,?)'


def _is_counter(value, low: int = 1, high: int | None = None) -> bool:
    """A real int (bool excluded) inside [low, high)."""
    if type(value) is not int or value < low:
        return False
    return high is None or value < high


def _packet(value):
    """Validate a legacy worker packet; returns (frozen packet, canonical bytes)."""
    packet = IC._frozen(value)
    kind = packet.get('type') if isinstance(packet, dict) else None
    if kind != 'worker_error':
        if not isinstance(kind, str) or kind not in _KIND_FIELDS:
            raise ValueError('invalid_trial_worker_packet')
        IC._fields(packet, {*_COMMON_FIELDS, *_KIND_FIELDS[kind]})
        IC._digest(packet['input_hash'])
    else:
        IC._fields(packet, _ERROR_FIELDS)
        IC._text(packet['reason'], 1000)
        IC._text(packet['error_type'], 128)
    version_ok = type(packet['version']) is int and packet['version'] == 1
    if not version_ok or not _is_counter(packet['sequence'], high=2**63):
        raise ValueError('invalid_trial_worker_packet')
    encoded = IM._json(packet).encode('utf-8')
    if len(encoded) > MAX_PACKET_BYTES:
        raise ValueError('trial_worker_packet_too_large')
    return packet, encoded


def _metadata(row):
    return dict(
        sequence=row['sequence'],
        kind=row['kind'],
        payload_hash=row['payload_hash'],
        late=bool(row['late']),
    )


def decode_trace(blobs, brain, row):
    """Reassemble and verify one stored observation; any defect reads as unavailable."""
    most_chunks = MAX_PACKET_BYTES // MAX_ASSET_BYTES
    try:
        chunk_hashes = json.loads(row['blob_hashes_json'])
        if not isinstance(chunk_hashes, list) or not 1 <= len(chunk_hashes) <= most_chunks:
            raise AssetUnavailable('invalid_trial_trace_chunks')
        payload = b''.join(blobs.read(brain, chunk) for chunk in chunk_hashes)
        intact = hashlib.sha256(payload).hexdigest() == row['payload_hash']
        if len(payload) > MAX_PACKET_BYTES or not intact:
            raise AssetUnavailable('trial_trace_hash_mismatch')
        return json.loads(payload)
    except (TypeError, UnicodeError, ValueError) as exc:
        raise AssetUnavailable('trial_trace_unavailable') from exc


def _workspace_receipt(attempt_row):
    if attempt_row and attempt_row['workspace_json']:
        return json.loads(attempt_row['workspace_json'])
    return None


def _require_receipt(receipt, trial_id, attempt, failure) -> None:
    """Raise `failure` unless the workspace receipt names exactly this trial and attempt."""
    names_trial = type(receipt) is dict and receipt.get('trial_id') == trial_id
    if not names_trial or type(receipt.get('attempt')) is not int or receipt['attempt'] != attempt:
        raise failure('trial_trace_identity_drift')


def _legacy_identity_ok(packet, receipt, trial_id, attempt) -> bool:
    if packet['type'] == 'worker_error':
        return True
    return bool(receipt) and (
        packet['trial_id'] == trial_id
        and type(packet['attempt']) is int
        and packet['attempt'] == attempt
        and packet['input_hash'] == receipt['input_hash']
    )


class TrialEvidence:
    def __init__(self, trials):
        self.trials = trials

    def _decode(self, brain, stored):
        return decode_trace(self.trials.blobs, brain, stored)

    def _decoder(self, brain):
        return lambda stored: self._decode(brain, stored)

    def read(self, principal, identifier, attempt, sequence):
        brain_id = IM._brain(principal)
        if not (_is_counter(attempt) and _is_counter(sequence)):
            raise ValueError('invalid_trial_trace_identity')
        store = self.trials.store
        if IM._schema_version(store) < 3:
            raise PermissionError('trial_record_unavailable')
        with closing(store._conn()) as db:
            self.trials._row(db, brain_id, identifier)
            found = db.execute(
                _ONE_OBSERVATION, (identifier, brain_id, attempt, sequence)
            ).fetchone()
            if not found:
                raise PermissionError('trial_record_unavailable')
            decoded = self._decode(brain_id, found)
            if not is_observation2(decoded):
                return decoded
            attempt_row = db.execute(
                'SELECT workspace_json FROM improvement_trial_attempts WHERE trial_id=? AND attempt=?',
                (identifier, attempt),
            ).fetchone()
            receipt = _workspace_receipt(attempt_row)
            _require_receipt(receipt, identifier, attempt, AssetUnavailable)
            history = db.execute(_ATTEMPT_HISTORY, (identifier, brain_id, attempt)).fetchall()
            return validate_history(
                history, self._decoder(brain_id), kind='trial', receipt=receipt, selected=sequence
            )

    @staticmethod
    def _check_fresh_write(db, identifier, trial, number, native, packet, renew):
        """Rules for an on-time observation: current attempt, open trial, valid lease, no gaps."""
        if number != trial['attempt']:
            raise IM.ConflictError('trial_trace_attempt_stale')
        if trial['status'] not in _WRITABLE:
            raise IM.ConflictError('trial_trace_frozen')
        renew()
        if not native and db.execute(_HAS_COMPLETION, (identifier, number)).fetchone():
            raise IM.ConflictError('trial_trace_frozen')
        highest = db.execute(_HIGHEST_SEQUENCE, (identifier, number)).fetchone()[0]
        if not native and packet['sequence'] != highest + 1:
            raise IM.ConflictError('trial_trace_sequence_gap')

    def append(
        self,
        principal,
        identifier,
        value,
        *,
        lease_token,
        expected_generation=None,
        attempt=None,
        late=False,
    ):
        brain_id = IM._brain(principal)
        native = is_observation2(value)
        packet, raw = (candidate if native else _packet)(value)
        kind = (packet['body'] if native else packet)['type']
        token_ok = isinstance(lease_token, str) and 1 <= len(lease_token) <= 256
        if not token_ok or type(late) is not bool:
            raise IM.ConflictError('trial_trace_writer_unbound')
        store = self.trials.store
        with store._Tx(store) as db:
            trial = self.trials._row(db, brain_id, identifier)
            number = trial['attempt'] if attempt is None else attempt
            if not _is_counter(number) or number > trial['attempt']:
                raise IM.ConflictError('trial_trace_attempt_stale')
            attempt_row = db.execute(
                'SELECT * FROM improvement_trial_attempts WHERE trial_id=? AND attempt=?',
                (identifier, number),
            ).fetchone()
            claimed = hashlib.sha256(lease_token.encode()).hexdigest()
            bound_hash = attempt_row['writer_hash']
            if not bound_hash or not secrets.compare_digest(claimed, bound_hash):
                raise IM.ConflictError('trial_trace_writer_unbound')
            receipt = _workspace_receipt(attempt_row)
            history = db.execute(_ATTEMPT_HISTORY, (identifier, brain_id, number)).fetchall()
            decoder = self._decoder(brain_id)
            if not native:
                reject_v2_history(history, decoder)
                if not _legacy_identity_ok(packet, receipt, identifier, number):
                    raise IM.ConflictError('trial_trace_identity_drift')
            else:
                _require_receipt(receipt, identifier, number, IM.ConflictError)
                validate_history(
                    history,
                    decoder,
                    kind='trial',
                    receipt=receipt,
                    incoming=packet,
                    raw=raw,
                    late=late,
                )
            sequence = packet['sequence']
            existing = db.execute(_SAME_SEQUENCE, (identifier, number, sequence)).fetchone()
            payload_hash = hashlib.sha256(raw).hexdigest()
            if existing:
                # A replay of the same packet is fine; a different one under that number is not.
                if existing['payload_hash'] != payload_hash:
                    raise IM.ConflictError('trial_trace_payload_conflict')
                self._decode(brain_id, existing)
                return _metadata(existing)

            def renew():
                self.trials._leased(
                    db, principal, identifier, expected_generation, lease_token, time.time()
                )

            on_time = not late
            if on_time:
                self._check_fresh_write(db, identifier, trial, number, native, packet, renew)
            elif number == trial['attempt'] and trial['status'] not in _SETTLED:
                raise IM.ConflictError('trial_trace_not_late')
            chunks = [
                self.trials.blobs.write(brain_id, raw[start : start + MAX_ASSET_BYTES])
                for start in range(0, len(raw), MAX_ASSET_BYTES)
            ]
            if on_time:
                renew()
            stored_at = time.time()
            db.execute(
                _STORE,
                (
                    identifier,
                    brain_id,
                    number,
                    sequence,
                    kind,
                    payload_hash,
                    IM._json(chunks),
                    int(late),
                    stored_at,
                ),
            )
            return {'sequence': sequence, 'kind': kind, 'payload_hash': payload_hash, 'late': late}
