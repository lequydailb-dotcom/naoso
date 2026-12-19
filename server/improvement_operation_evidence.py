"""Encrypted trace packets of one improvement role, written once and never changed.

Evidence that arrives late is still stored, but storing it never gives the writer its
authority back.
"""

import contextlib
import hashlib
import json
import secrets
import time

import improvement_store as IM
from improvement_blobs import MAX_ASSET_BYTES, AssetUnavailable
from improvement_observation_history import (
    candidate,
    is_observation2,
    reject_v2_history,
    validate_history,
)
from improvement_operation_execution import OperationExecution
from improvement_operation_protocol import operation_packet
from improvement_operation_schema import TERMINAL
from improvement_trial_evidence import _metadata, decode_trace
from improvement_trial_records import _brain

_OBSERVATIONS = 'improvement_operation_observations'
_ATTEMPTS = 'improvement_operation_attempts'
_KEYED = 'WHERE operation_id=? AND brain_id=? AND attempt=?'
_ONE_OBSERVATION = f'SELECT * FROM {_OBSERVATIONS} {_KEYED} AND sequence=?'
_ALL_OBSERVATIONS = f'SELECT * FROM {_OBSERVATIONS} {_KEYED} ORDER BY sequence'
_ATTEMPT_ROW = f'SELECT * FROM {_ATTEMPTS} {_KEYED}'
_WORKER_DONE = f"SELECT 1 FROM {_OBSERVATIONS} {_KEYED} AND kind='worker_complete'"
_LAST_SEQUENCE = f'SELECT COALESCE(MAX(sequence), 0) FROM {_OBSERVATIONS} {_KEYED}'
_STORE_OBSERVATION = f'INSERT INTO {_OBSERVATIONS} VALUES(?,?,?,?,?,?,?,?,?)'

# Error codes; callers and tests match on them.
_DRIFT = 'operation_trace_identity_drift'
_NOT_WRITER = 'operation_trace_writer_unbound'
_FROZEN = 'operation_trace_frozen'
_GAP = 'operation_trace_sequence_gap'
_STALE = 'operation_trace_attempt_stale'
_PAYLOAD_CONFLICT = 'operation_trace_payload_conflict'
_NOT_LATE = 'operation_trace_not_late'
_UNAVAILABLE = 'operation_trace_unavailable'
_BAD_IDENTITY = 'invalid_operation_trace_identity'

_RECEIPT_KEYS = ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')
_WRITABLE = ('prepared', 'running')
_SEQUENCE_LIMIT = 2**63
_TOKEN_MAX = 256


def _receipt(workspace_json):
    """The workspace receipt stored on an attempt, None when there is none."""
    return json.loads(workspace_json) if workspace_json else None


def _receipt_names(receipt, identifier, attempt) -> bool:
    """The receipt belongs to this operation and this attempt."""
    return (
        type(receipt) is dict
        and receipt.get('operation_id') == identifier
        and type(receipt.get('attempt')) is int
        and receipt['attempt'] == attempt
    )


def _legacy_identity_ok(packet, receipt, identifier) -> bool:
    """A version 2 packet matches its receipt; worker errors carry no identity to match."""
    if packet['type'] == 'worker_error':
        return True
    return (
        receipt is not None
        and all(packet[name] == receipt[name] for name in _RECEIPT_KEYS)
        and packet['operation_id'] == identifier
    )


def _chunks(raw: bytes):
    for start in range(0, len(raw), MAX_ASSET_BYTES):
        yield raw[start : start + MAX_ASSET_BYTES]


class OperationEvidence:
    def __init__(self, execution):
        if type(execution) is not OperationExecution:
            raise TypeError('concrete_operation_evidence_required')
        self.execution = execution

    def _decoder(self, brain):
        blobs = self.execution.blobs
        return lambda stored: decode_trace(blobs, brain, stored)

    def read(self, principal, identifier, attempt, sequence):
        well_formed = (
            type(attempt) is int
            and attempt in (1, 2)
            and type(sequence) is int
            and 1 <= sequence < _SEQUENCE_LIMIT
        )
        if not well_formed:
            raise ValueError(_BAD_IDENTITY)
        self.execution.records.get(principal, identifier)
        brain_id = _brain(principal)
        keys = (identifier, brain_id, attempt)
        decode = self._decoder(brain_id)
        with contextlib.closing(self.execution.store._conn()) as db:
            stored = db.execute(_ONE_OBSERVATION, (*keys, sequence)).fetchone()
            if stored is None:
                raise PermissionError(_UNAVAILABLE)
            decoded = decode(stored)
            if not is_observation2(decoded):
                legacy, _raw = operation_packet(decoded)
                return legacy
            owner = db.execute(_ATTEMPT_ROW, keys).fetchone()
            receipt = _receipt(owner['workspace_json']) if owner else None
            if not _receipt_names(receipt, identifier, attempt):
                raise AssetUnavailable(_DRIFT)
            trail = db.execute(_ALL_OBSERVATIONS, keys).fetchall()
            return validate_history(
                trail, decode, kind='operation', receipt=receipt, selected=sequence
            )

    def _writer_attempt(self, db, keys, token):
        """The attempt row, once the lease token is shown to be its writer's."""
        found = db.execute(_ATTEMPT_ROW, keys).fetchone()
        expected = found['writer_hash'] if found is not None else None
        presented = hashlib.sha256(token.encode()).hexdigest()
        if not expected or not secrets.compare_digest(presented, expected):
            raise IM.ConflictError(_NOT_WRITER)
        return found

    def _check_history(self, db, keys, packet, receipt, native, late, decode):
        identifier, _brain_id, number = keys
        trail = db.execute(_ALL_OBSERVATIONS, keys).fetchall()
        if not native:
            reject_v2_history(trail, decode)
            if not _legacy_identity_ok(packet, receipt, identifier):
                raise IM.ConflictError(_DRIFT)
            return
        if not _receipt_names(receipt, identifier, number):
            raise IM.ConflictError(_DRIFT)
        from improvement_native_protocol import _canonical

        validate_history(
            trail,
            decode,
            kind='operation',
            receipt=receipt,
            incoming=packet,
            raw=_canonical(packet),
            late=late,
        )

    def _check_open(self, db, keys, row, packet, native, lease):
        """A live write: the lease holds, the attempt is current and still running, and a
        version 2 packet comes next in sequence after a worker that has not completed."""
        principal, generation, token = lease
        identifier, _brain_id, number = keys
        self.execution._leased(db, principal, identifier, generation, token, time.time())
        current = number == row['attempt'] and row['status'] in _WRITABLE
        if not current or (not native and db.execute(_WORKER_DONE, keys).fetchone()):
            raise IM.ConflictError(_FROZEN)
        if not native and packet['sequence'] != db.execute(_LAST_SEQUENCE, keys).fetchone()[0] + 1:
            raise IM.ConflictError(_GAP)

    def _admit(self, db, principal, identifier, packet, digest, token, generation, chosen, late):
        """Check one write; returns (operation row, attempt number, existing observation or
        None). A packet already stored with the same hash comes back as that observation."""
        row = self.execution._row(db, principal, identifier)
        latest = row['attempt']
        number = latest if chosen is None else chosen
        if type(number) is not int or not 1 <= number <= latest:
            raise IM.ConflictError(_STALE)
        keys = (identifier, row['brain_id'], number)
        owner = self._writer_attempt(db, keys, token)
        observed2 = is_observation2(packet)
        decode = self._decoder(row['brain_id'])
        receipt = _receipt(owner['workspace_json'])
        self._check_history(db, keys, packet, receipt, observed2, late, decode)
        existing = db.execute(_ONE_OBSERVATION, (*keys, packet['sequence'])).fetchone()
        if existing is not None:
            if existing['payload_hash'] != digest:
                raise IM.ConflictError(_PAYLOAD_CONFLICT)
            decode(existing)
            return row, number, existing
        if not late:
            self._check_open(db, keys, row, packet, observed2, (principal, generation, token))
        elif number == latest and row['status'] not in TERMINAL:
            raise IM.ConflictError(_NOT_LATE)
        return row, number, None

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
        brain_id = _brain(principal)
        observed2 = is_observation2(value)
        packet, raw = (candidate if observed2 else operation_packet)(value)
        kind = packet['body']['type'] if observed2 else packet['type']
        token_ok = type(lease_token) is str and 1 <= len(lease_token) <= _TOKEN_MAX
        if not token_ok or type(late) is not bool:
            raise IM.ConflictError(_NOT_WRITER)
        payload_hash = hashlib.sha256(raw).hexdigest()
        store = self.execution.store
        checks = (packet, payload_hash, lease_token, expected_generation)
        with contextlib.closing(store._conn()) as db:
            _row, number, stored = self._admit(db, principal, identifier, *checks, attempt, late)
        if stored is not None:
            return _metadata(stored)
        pieces = [self.execution.blobs.write(brain_id, piece) for piece in _chunks(raw)]
        with store._Tx(store) as db:
            _row, number, stored = self._admit(db, principal, identifier, *checks, number, late)
            if stored is not None:
                return _metadata(stored)
            record = (
                identifier,
                brain_id,
                number,
                packet['sequence'],
                kind,
                payload_hash,
                IM._json(pieces),
                int(late),
                time.time(),
            )
            db.execute(_STORE_OBSERVATION, record)
        return dict(sequence=packet['sequence'], kind=kind, payload_hash=payload_hash, late=late)
