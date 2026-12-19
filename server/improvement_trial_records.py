"""Read the stored trial context and revoke its grant durably, with no dependency on live sources.

Readers may go through ImprovementStore.read_existing. Neither operation migrates a schema, sets up an ordinary
source, probes native authentication or runs queries against a source.
"""

from __future__ import annotations

import hashlib
import json
import time
from contextlib import closing

import improvement_store as IM
from improvement_blobs import MAX_ASSET_BYTES, AssetUnavailable
from resonance_store import Principal

MAX_BINDING_BYTES = 8 * MAX_ASSET_BYTES
_MAX_CHUNKS = MAX_BINDING_BYTES // MAX_ASSET_BYTES
_FIRST_SCHEMA_WITH_CONTEXTS = 3
_UNAVAILABLE = 'trial_context_unavailable'
_REVOKE_EVENT = 'trial_context_revoke'
_CONTEXT_SQL = 'SELECT * FROM improvement_trial_contexts WHERE brain_id=? AND experiment_id=?'
_GRANT_SQL = 'SELECT * FROM improvement_trial_context_grants WHERE context_id=? AND brain_id=?'
_REVOKE_SQL = (
    "UPDATE improvement_trial_context_grants SET status='revoked',generation=generation+1,revoked_at=? "
    'WHERE context_id=?'
)
# each stored hash column and the binding part it must match
_BINDING_CHECKS = (
    ('context_hash', lambda binding: binding['capture']['baseline_context']),
    ('engine_config_hash', lambda binding: binding['engine_config']),
    ('grant_hash', lambda binding: binding['grant']),
    ('scope_hash', lambda binding: binding['scope']),
)
# public field name and the context row column it comes from
_ROW_FIELDS = (
    ('context_id', 'id'),
    ('experiment_id', 'experiment_id'),
    ('baseline_context_hash', 'context_hash'),
    ('scope_hash', 'scope_hash'),
    ('grant_hash', 'grant_hash'),
    ('engine_config_hash', 'engine_config_hash'),
)


def _brain(principal):
    if not isinstance(principal, Principal):
        raise PermissionError('owner_required')
    return IM._brain(principal)


def _one_or_refuse(cursor):
    found = cursor.fetchone()
    if found is None:
        raise PermissionError(_UNAVAILABLE)
    return found


class HostContextRecords:
    def __init__(self, assets):
        if type(assets) is not IM.ImprovementStore:
            raise TypeError('concrete_trial_records_required')
        self.assets = assets
        self.store = assets.store
        self.blobs = assets.blobs

    @staticmethod
    def _row(connection, brain, experiment):
        return _one_or_refuse(connection.execute(_CONTEXT_SQL, (brain, experiment)))

    @staticmethod
    def _grant(connection, row):
        return _one_or_refuse(connection.execute(_GRANT_SQL, (row['id'], row['brain_id'])))

    def _joined_bytes(self, row) -> bytes:
        chunks = json.loads(row['blob_hashes_json'])
        if not isinstance(chunks, list) or not 1 <= len(chunks) <= _MAX_CHUNKS:
            raise AssetUnavailable('invalid_trial_context_chunks')
        joined = b''.join(self.blobs.read(row['brain_id'], chunk) for chunk in chunks)
        too_big = len(joined) > MAX_BINDING_BYTES
        if too_big or hashlib.sha256(joined).hexdigest() != row['binding_hash']:
            raise AssetUnavailable('trial_context_hash_mismatch')
        return joined

    def _decode(self, row):
        try:
            binding = json.loads(self._joined_bytes(row))
            for column, part_of in _BINDING_CHECKS:
                if IM._hash(part_of(binding)) != row[column]:
                    raise AssetUnavailable('trial_context_reference_mismatch')
        except (ValueError, TypeError, KeyError, UnicodeError) as error:
            raise AssetUnavailable(_UNAVAILABLE) from error
        return binding

    def _public(self, connection, row):
        grant = self._grant(connection, row)
        binding = self._decode(row)
        view = {name: row[column] for name, column in _ROW_FIELDS}
        view['engine_config'] = binding['engine_config']
        view['target_generations'] = json.loads(row['target_generations_json'])
        view['policy_version'] = row['policy_version']
        view['grant_status'] = grant['status']
        view['generation'] = grant['generation']
        return view

    def _require_schema(self) -> None:
        if IM._schema_version(self.store) < _FIRST_SCHEMA_WITH_CONTEXTS:
            raise PermissionError(_UNAVAILABLE)

    def get(self, principal, experiment_id):
        brain = _brain(principal)
        self._require_schema()
        with closing(self.store._conn()) as connection:
            row = self._row(connection, brain, experiment_id)
            return self._public(connection, row)

    def revoke(self, principal, experiment_id, *, expected_generation, event_key):
        brain = _brain(principal)
        self._require_schema()
        request = {'experiment_id': experiment_id, 'expected_generation': expected_generation}
        with self.store._Tx(self.store) as connection:
            earlier = self.assets._replay(connection, brain, event_key, _REVOKE_EVENT, request)
            if earlier is not None:
                return earlier
            row = self._row(connection, brain, experiment_id)
            grant = self._grant(connection, row)
            current = (
                type(expected_generation) is int and grant['generation'] == expected_generation
            )
            if not current or grant['status'] != 'active':
                raise IM.ConflictError('trial_context_grant_stale')
            connection.execute(_REVOKE_SQL, (time.time(), row['id']))
            outcome = self._public(connection, row)
            self.assets._event(connection, principal, event_key, _REVOKE_EVENT, request, outcome)
            return outcome
