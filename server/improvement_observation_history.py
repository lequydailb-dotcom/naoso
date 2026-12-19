"""History checks for encrypted observation2 traces, shared by the two existing append owners.

Nothing here owns a schema, a lease or the right to complete a trace. A gap that arrives late is
still a gap, and a late completion or drain never closes an active successful trace. Legacy
target reads keep their current meaning: they do not newly vouch for a whole history someone
injected with SQL behind the append owners' backs."""

import hashlib

import improvement_store
from improvement_blobs import AssetUnavailable
from improvement_native_observation import observation_binding, validate_observation2
from improvement_native_protocol import _canonical, _parse

_SEQUENCE_LIMIT = 2**63
_PACKET_ERRORS = (ValueError, TypeError, KeyError)
_MISMATCH = 'native_trace_metadata_mismatch'


def _conflict(code: str):
    return improvement_store.ConflictError(code)


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def is_observation2(value):
    if type(value) is not dict:
        return False
    version = value.get('version')
    return type(version) is int and version == 2


def _well_formed(packet) -> bool:
    if not is_observation2(packet):
        return False
    number = packet.get('sequence')
    if type(number) is not int or not 0 < number < _SEQUENCE_LIMIT:
        return False
    body = packet.get('body')
    return type(body) is dict and type(body.get('type')) is str


def candidate(value):
    encoded = _canonical(value)
    parsed = _parse(encoded)
    if _well_formed(parsed):
        return parsed, encoded
    raise ValueError('invalid_native_trace_packet')


def reject_v2_history(rows, decode):
    # Version 1 serialization and validation stay exactly as they were; this only catches the
    # newly forbidden mix of versions, before a version 1 replay is returned too.
    if any(is_observation2(decode(row)) for row in rows):
        raise _conflict('native_trace_version_mixed')


class _Walk:
    """Running order state while packets are checked one by one, in sequence order."""

    def __init__(self, kind, receipt):
        self.kind = kind
        self.receipt = receipt
        self.binding = None
        self.last = 0
        self.per_source = {'guardian': 0, 'worker': 0}
        self.frozen = False

    def _stored_row_matches(self, row, value, number, canonical: bytes) -> bool:
        if _digest(canonical) != row['payload_hash']:
            return False
        flag = row['late']
        return type(flag) is int and flag in (0, 1) and value.get('sequence') == number

    def advance(self, number, value, row, late):
        """Check one packet against everything before it and return the validated packet."""
        has_row = row is not None
        canonical = _canonical(value)
        if has_row and not self._stored_row_matches(row, value, number, canonical):
            raise AssetUnavailable(_MISMATCH)
        if number == 1:
            self.binding = observation_binding(value, kind=self.kind, receipt=self.receipt)
        origin = value.get('source')
        if origin not in self.per_source:
            raise ValueError('invalid_native_trace_source')
        arrived_late = bool(row['late']) if has_row else late
        # Global order: strictly increasing, and gapless unless the packet came late.
        if number <= self.last or not (arrived_late or number == self.last + 1):
            raise _conflict('native_trace_sequence_gap')
        source_seq = value.get('source_sequence')
        previous = self.per_source[origin]
        in_order = type(source_seq) is int and source_seq > previous
        if not in_order or not (arrived_late or source_seq == previous + 1):
            raise _conflict('native_trace_source_sequence_gap')
        packet = validate_observation2(
            value,
            binding=self.binding,
            expected_sequence=number,
            expected_source_sequence=source_seq,
        )
        if has_row and packet['body']['type'] != row['kind']:
            raise AssetUnavailable(_MISMATCH)
        if not arrived_late:
            if self.frozen:
                raise _conflict('native_trace_frozen')
            # A punctual drain from the guardian closes the trace to further punctual packets.
            self.frozen = origin == 'guardian' and packet['body']['type'] == 'drained'
        self.last = number
        self.per_source[origin] = source_seq
        return packet


def validate_history(
    rows, decode, *, kind, receipt, incoming=None, raw=None, late=False, selected=None
):
    """Check the packets one at a time, never holding the whole decrypted stream.

    A late incoming packet may fill a gap as long as both the global order and the per-source
    order stay strict. Source counters never imply authorization or a phase order across
    sources. Returns the validated packet numbered `selected`, if any."""
    by_sequence = {row['sequence']: row for row in rows}
    numbers = set(by_sequence)
    if incoming is not None:
        replay = by_sequence.get(incoming['sequence'])
        if replay is not None and replay['payload_hash'] != _digest(raw):
            raise _conflict('native_trace_payload_conflict')
        numbers.add(incoming['sequence'])
    ordered = sorted(numbers)
    if receipt is None or not ordered or ordered[0] != 1:
        raise _conflict('native_trace_binding_anchor_missing')
    walk = _Walk(kind, receipt)
    chosen = None
    for number in ordered:
        row = by_sequence.get(number)
        value = incoming if row is None else decode(row)
        if not is_observation2(value):
            raise _conflict('native_trace_version_mixed')
        try:
            packet = walk.advance(number, value, row, late)
        except _PACKET_ERRORS as error:
            # A stored row that fails is damaged history; a bad incoming packet is the caller's.
            if row is not None:
                raise AssetUnavailable('native_trace_history_unavailable') from error
            raise
        if number == selected:
            chosen = packet
    return chosen
