"""Owner-scoped authoring metadata, read cold: no bodies, settings or engines are ever loaded."""

from __future__ import annotations

import json
import time
from contextlib import closing

import improvement_cases as IC
import improvement_store as IM
from improvement_trial_records import _brain

# Columns copied as they are into the public view of a candidate.
_PUBLIC_FIELDS = (
    'context_id',
    'experiment_id',
    'target_id',
    'base_revision_id',
    'base_hash',
    'base_generation',
    'ordinal',
    'content_hash',
    'byte_size',
    'patch_hash',
    'provenance_hash',
    'semantic_status',
    'created_at',
)
_AUTHORITY_COLUMNS = (
    'SELECT a.*,g.generation,g.status,g.revoked_at FROM improvement_candidate_authorities a '
    'JOIN improvement_candidate_authority_grants g ON g.authority_id=a.id AND g.brain_id=a.brain_id '
)
_CONTEXTS_QUERY = (
    'SELECT c.*,g.generation AS grant_generation,g.status AS grant_status,'
    't.id AS target_id,t.generation AS current_generation '
    'FROM improvement_trial_contexts c '
    'JOIN improvement_trial_context_grants g ON g.context_id=c.id AND g.brain_id=c.brain_id '
    'JOIN improvement_targets t ON t.brain_id=c.brain_id AND t.canonical_ref=? '
    "AND t.kind='skill' AND t.status='live' "
    'WHERE c.brain_id=? AND c.id>? '
    'AND EXISTS(SELECT 1 FROM json_each(c.target_generations_json) WHERE key=t.id) '
    'ORDER BY c.id LIMIT ?'
)
_REVOKE_EVENT = 'candidate_authority_revoke'


def identifier(value):
    """Return `value` when it is a well-formed record id, else raise ValueError."""
    if type(value) is str and IC._ID.fullmatch(value):
        return value
    raise ValueError('invalid_candidate_identifier')


class CandidateRecords:
    def __init__(self, assets):
        if type(assets) is not IM.ImprovementStore:
            raise TypeError('concrete_candidate_records_required')
        self.assets = assets
        self.store = assets.store
        self.blobs = assets.blobs

    def _schema_at_least(self, version):
        return IM._schema_version(self.store) >= version

    def _reader(self):
        """A connection with a read transaction open, closed when the block ends."""
        connection = self.store._conn()
        connection.execute('BEGIN')
        return closing(connection)

    @staticmethod
    def _row(connection, brain, candidate_id):
        found = connection.execute(
            'SELECT * FROM improvement_skill_candidates WHERE id=? AND brain_id=?',
            (candidate_id, brain),
        ).fetchone()
        if found is None:
            raise PermissionError('candidate_unavailable')
        return found

    @staticmethod
    def _authority(connection, brain, authority_id):
        found = connection.execute(
            _AUTHORITY_COLUMNS + 'WHERE a.id=? AND a.brain_id=?', (authority_id, brain)
        ).fetchone()
        if found is None:
            raise PermissionError('candidate_authority_unavailable')
        return found

    @staticmethod
    def _authority_public(row):
        view = {'authority_id': row['id']}
        for key in ('kind', 'generation', 'status', 'start', 'end', 'before_hash', 'after_hash'):
            view[key] = row[key]
        return view

    def _public(self, connection, row):
        view = {key: row[key] for key in _PUBLIC_FIELDS}
        view['candidate_id'] = row['id']
        view['keep_base'] = row['content_hash'] == row['base_hash']
        # The active grant wins, then the newest one.
        newest = connection.execute(
            _AUTHORITY_COLUMNS + 'WHERE a.brain_id=? AND (a.id=? OR a.candidate_id=?) '
            "ORDER BY CASE g.status WHEN 'active' THEN 0 ELSE 1 END,a.created_at DESC,a.id DESC",
            (row['brain_id'], row['authority_id'], row['id']),
        ).fetchone()
        view['edit_authority'] = None if newest is None else self._authority_public(newest)
        grant = connection.execute(
            'SELECT generation,status FROM improvement_trial_context_grants '
            'WHERE context_id=? AND brain_id=?',
            (row['context_id'], row['brain_id']),
        ).fetchone()
        if grant is None:
            view['context_grant'] = {'generation': None, 'status': 'unavailable'}
        else:
            view['context_grant'] = dict(grant)
        return view

    def get(self, principal, candidate_id):
        brain = _brain(principal)
        identifier(candidate_id)
        if not self._schema_at_least(4):
            raise PermissionError('candidate_unavailable')
        with self._reader() as connection:
            return self._public(connection, self._row(connection, brain, candidate_id))

    def list(self, principal, experiment_id):
        brain = _brain(principal)
        identifier(experiment_id)
        if not self._schema_at_least(4):
            return []
        with self._reader() as connection:
            ordered = connection.execute(
                'SELECT * FROM improvement_skill_candidates WHERE brain_id=? AND experiment_id=? '
                'ORDER BY ordinal',
                (brain, experiment_id),
            )
            return [self._public(connection, row) for row in ordered]

    @staticmethod
    def _verified_contract(connection, brain, association, context):
        """The contract manifest an association names, after checking it was not altered."""
        stored = connection.execute(
            'SELECT contract_json,manifest_hash FROM improvement_contracts WHERE brain_id=? AND id=?',
            (brain, association.get('contract_id')),
        ).fetchone()
        intact = (
            stored is not None
            and stored['manifest_hash'] == association.get('contract_hash')
            and context['grant_hash'] == association.get('grant_hash')
        )
        if not intact:
            raise IM.ConflictError('candidate_context_association_changed')
        manifest = json.loads(stored['contract_json'])
        if IM._hash(manifest) != stored['manifest_hash']:
            raise IM.ConflictError('candidate_context_association_changed')
        return manifest

    @staticmethod
    def _objectives(connection, brain, context):
        """Public objective metadata only, read from the existing immutable association."""
        by_contract = {}
        events = connection.execute(
            'SELECT result_json FROM improvement_events WHERE brain_id=? '
            "AND operation='owner_trial_case_set' ORDER BY id",
            (brain,),
        )
        for event in events:
            association = json.loads(event[0])
            same_context = association.get('context_id') == context['id']
            same_experiment = association.get('experiment_id') == context['experiment_id']
            if not (same_context and same_experiment):
                continue
            manifest = CandidateRecords._verified_contract(connection, brain, association, context)
            contract_id = association['contract_id']
            by_contract[contract_id] = {
                'contract_id': contract_id,
                'objective': manifest['objective'],
            }
        return list(by_contract.values())

    def _context_item(self, connection, brain, row):
        generations = json.loads(row['target_generations_json'])
        return {
            'context_id': row['id'],
            'experiment_id': row['experiment_id'],
            'target_id': row['target_id'],
            'created_at': row['created_at'],
            'grant_status': row['grant_status'],
            'generation': row['grant_generation'],
            'base_generation': generations[row['target_id']],
            'current_generation': row['current_generation'],
            'objectives': self._objectives(connection, brain, row),
        }

    def contexts(self, principal, canonical_ref, *, cursor=None, limit=50):
        brain = _brain(principal)
        valid_ref = (
            type(canonical_ref) is str
            and IM._SOURCE.fullmatch(canonical_ref)
            and canonical_ref.startswith('skills/')
        )
        valid_limit = type(limit) is int and 1 <= limit <= 100
        if not (valid_ref and valid_limit):
            raise ValueError('invalid_candidate_context_request')
        if cursor is not None:
            identifier(cursor)
        if not self._schema_at_least(3):
            return {'items': [], 'next_cursor': None}
        with self._reader() as connection:
            page = connection.execute(
                _CONTEXTS_QUERY, (canonical_ref, brain, cursor or '', limit + 1)
            ).fetchall()
            items = [self._context_item(connection, brain, row) for row in page[:limit]]
            more = len(page) > limit
            return {'items': items, 'next_cursor': items[-1]['context_id'] if more else None}

    def revoke_authority(self, principal, authority_id, *, expected_generation, event_key):
        brain = _brain(principal)
        identifier(authority_id)
        if type(expected_generation) is not int or expected_generation < 1:
            raise ValueError('invalid_candidate_generation')
        if not self._schema_at_least(4):
            raise PermissionError('candidate_authority_unavailable')
        payload = {'authority_id': authority_id, 'expected_generation': expected_generation}
        with self.store._Tx(self.store) as connection:
            earlier = self.assets._replay(connection, brain, event_key, _REVOKE_EVENT, payload)
            if earlier is not None:
                return earlier
            current = self._authority(connection, brain, authority_id)
            if current['status'] != 'active' or current['generation'] != expected_generation:
                raise IM.ConflictError('candidate_authority_stale')
            connection.execute(
                'UPDATE improvement_candidate_authority_grants '
                "SET status='revoked',generation=generation+1,revoked_at=? "
                'WHERE authority_id=? AND brain_id=?',
                (time.time(), authority_id, brain),
            )
            outcome = self._authority_public(self._authority(connection, brain, authority_id))
            self.assets._event(connection, principal, event_key, _REVOKE_EVENT, payload, outcome)
            return outcome
