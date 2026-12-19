"""Durable records of owner experiments: metadata only.

Nothing here runs an engine, captures sources or recovers on its own. Every state change goes
through the owner's event log so a repeated request with the same key replays its first answer.
"""

from __future__ import annotations

import json
import time
from contextlib import closing

import improvement_cases as IC
import improvement_store as IM
from improvement_trial_records import _brain
from improvement_experiment_protocol import definition as _definition
from improvement_experiment_schema import TERMINAL_PHASES

# Host-observed reasons an experiment can be parked in the `blocked` phase.
_BLOCKERS = {
    'source_unavailable',
    'runtime_unavailable',
    'quota_unavailable',
    'candidate_unavailable',
    'cleanup_unavailable',
    'reviewer_unavailable',
}
# Reasons accepted when an owner (or the host) asks an experiment to stop.
_STOP_REASONS = {
    'owner_requested',
    'source_changed',
    'policy_changed',
    'candidate_rejected',
    'evidence_incomplete',
    'keep_base',
}

_SELECT_ONE = 'SELECT * FROM improvement_experiments WHERE id=? AND brain_id=?'
_CONTEXT_PINS = ('binding_hash', 'engine_config_hash', 'grant_hash', 'scope_hash', 'policy_version')
_ASSOCIATION_PINS = ('context_id', 'experiment_id', 'contract_id', 'contract_hash', 'grant_hash')
_REVISION_MANIFEST_KEYS = ('id', 'target_id', 'manifest_hash', 'content_hash')
_PUBLIC_COLUMNS = (
    ('experiment_id', 'id'),
    ('context_id', 'context_id'),
    ('target_id', 'target_id'),
    ('definition_hash', 'definition_hash'),
    ('phase', 'phase'),
    ('generation', 'generation'),
    ('verdict', 'verdict'),
    ('resume_from', 'resume_from'),
    ('blocker_hash', 'blocker_hash'),
    ('stop_kind', 'stop_kind'),
    ('created_at', 'created_at'),
    ('updated_at', 'updated_at'),
)


def _generation(value):
    """Reject anything but a positive int that fits a signed 64-bit column."""
    in_range = type(value) is int and 0 < value < 2**63
    if not in_range:
        raise ValueError('invalid_experiment_generation')


def _identifier(value):
    """Return value when it is a well-formed record id, else raise."""
    if type(value) is str and IC._ID.fullmatch(value):
        return value
    raise ValueError('invalid_experiment_identifier')


def _stale_for_change(row, expected_generation):
    """True when row moved on, or is already finished or stopping."""
    return row['generation'] != expected_generation or row['phase'] in (
        *TERMINAL_PHASES,
        'stopping',
    )


def _context_drifted(context, grant, value, expected_context_generation):
    if context['id'] != value['context_id']:
        return True
    if grant['generation'] != expected_context_generation:
        return True
    if grant['generation'] != value['context_generation']:
        return True
    pinned_targets = {value['target_id']: value['base_generation']}
    if json.loads(context['target_generations_json']) != pinned_targets:
        return True
    if context['context_hash'] != value['baseline_context_hash']:
        return True
    return any(context[key] != value[key] for key in _CONTEXT_PINS)


def _target_drifted(target, value):
    return (
        target['kind'] != 'skill'
        or target['status'] != 'live'
        or target['generation'] != value['base_generation']
        or target['current_revision_id'] != value['base_revision_id']
        or target['source_hash'] != value['base_hash']
        or target['ownership'] not in ('user_managed', 'user_protected')
    )


def _bundle_drifted(target, revision, bundle, value):
    manifest = json.loads(bundle['manifest_json'])
    if revision['target_id'] != target['id']:
        return True
    if revision['content_hash'] != value['base_hash']:
        return True
    if IM._hash(json.loads(revision['manifest_json'])) != revision['manifest_hash']:
        return True
    if bundle['manifest_hash'] != value['base_bundle_hash']:
        return True
    if IM._hash(manifest) != bundle['manifest_hash']:
        return True
    expected = [{key: revision[key] for key in _REVISION_MANIFEST_KEYS}]
    return manifest != expected


def _contract_drifted(contract, terms, value, evaluator_pin):
    wanted_metric = {
        'criterion_id': value['endpoint']['criterion_id'],
        'direction': 'higher',
        'aggregation': 'all_pass',
    }
    return (
        contract['manifest_hash'] != value['contract_hash']
        or IM._hash(terms) != contract['manifest_hash']
        or terms['evaluator'] != value['evaluator']
        or value['evaluator'] != evaluator_pin
        or terms['primary_metric'] != wanted_metric
    )


class ExperimentRecords:
    def __init__(self, assets):
        if type(assets) is not IM.ImprovementStore:
            raise TypeError('concrete_experiment_store_required')
        self.assets = assets
        self.store = assets.store
        self.blobs = assets.blobs

    @staticmethod
    def _row(connection, brain, identifier):
        found = connection.execute(_SELECT_ONE, (identifier, brain)).fetchone()
        if found is None:
            raise PermissionError('experiment_unavailable')
        return found

    def _available(self):
        if IM._schema_version(self.store) < 5:
            raise PermissionError('experiment_unavailable')

    @staticmethod
    def _public(row):
        """The owner-facing view of a row, after checking the stored definition still matches."""
        stored = _definition(json.loads(row['definition_json']))
        matches = (
            IM._hash(stored) == row['definition_hash']
            and stored['experiment_id'] == row['id']
            and stored['context_id'] == row['context_id']
            and stored['target_id'] == row['target_id']
        )
        if not matches:
            raise IM.ConflictError('experiment_definition_changed')
        view = {name: row[column] for name, column in _PUBLIC_COLUMNS}
        view['authority_status'] = 'not_checked'
        return view

    def _bound_in(self, connection, brain, value, expected_context_generation):
        """Check value against the authority stored in SQL right now.

        This is only the database half: Plans still have to observe the real sources before
        they commit anything.
        """
        from improvement_trial_records import HostContextRecords
        from improvement_trial_associations import _association
        from improvement_evaluation import EVALUATOR_PIN

        context = HostContextRecords._row(connection, brain, value['experiment_id'])
        grant = HostContextRecords._grant(connection, context)
        if grant['status'] != 'active':
            raise PermissionError('trial_source_grant_revoked')
        if _context_drifted(context, grant, value, expected_context_generation):
            raise IM.ConflictError('experiment_context_changed')

        policy = self.assets._policy(connection, brain)
        if policy['mode'] == 'off':
            raise PermissionError('improvement_disabled')
        if policy['version'] != value['policy_version']:
            raise IM.ConflictError('experiment_policy_changed')

        target = self.assets._target(connection, brain, value['target_id'])
        if _target_drifted(target, value):
            raise IM.ConflictError('experiment_base_changed')
        revision = IC.CaseStore._row(
            connection, 'improvement_revisions', brain, value['base_revision_id']
        )
        bundle = IC.CaseStore._row(
            connection, 'improvement_bundles', brain, value['base_bundle_id']
        )
        if _bundle_drifted(target, revision, bundle, value):
            raise IM.ConflictError('experiment_base_changed')

        contract = IC.CaseStore._row(
            connection, 'improvement_contracts', brain, value['contract_id']
        )
        terms = json.loads(contract['contract_json'])
        IC._contract(terms)
        if _contract_drifted(contract, terms, value, EVALUATOR_PIN):
            raise IM.ConflictError('experiment_contract_changed')

        case_set = IC.CaseStore._row(
            connection, 'improvement_case_sets', brain, value['case_set_id']
        )
        listed_hash = case_set['manifest_hash']
        if listed_hash != value['case_set_hash'] or (
            IM._hash(json.loads(case_set['manifest_json'])) != listed_hash
        ):
            raise IM.ConflictError('experiment_case_set_changed')
        linked = _association(connection, brain, value['case_set_id'])
        if linked is None or any(linked.get(key) != value[key] for key in _ASSOCIATION_PINS):
            raise PermissionError('experiment_case_set_unassociated')
        if linked['manifest_hash'] != value['case_set_hash']:
            raise IM.ConflictError('experiment_case_set_changed')

    def _finish(self, connection, principal, brain, experiment_id, event_key, kind, payload):
        """Read back the changed row, log the event and return the public view."""
        view = self._public(self._row(connection, brain, experiment_id))
        self.assets._event(connection, principal, event_key, kind, payload, view)
        return view

    def create(self, principal, definition, *, expected_context_generation, event_key):
        """Store a proposed experiment. Grants no source, trial or model access."""
        _brain(principal)  # rejects a bad principal before any work
        value = _definition(definition)
        _generation(expected_context_generation)
        IM.ensure(self.store)
        with self.store._Tx(self.store) as connection:
            return self._create_in(
                connection, principal, value, expected_context_generation, event_key
            )

    def _create_in(self, connection, principal, value, expected_context_generation, event_key):
        """Create inside a transaction the caller already owns (no nested transaction)."""
        IC.CaseStore(self.assets)._own_transaction(connection)
        brain = _brain(principal)
        value = _definition(value)
        _generation(expected_context_generation)
        payload = {'definition': value, 'expected_context_generation': expected_context_generation}
        earlier = self.assets._replay(connection, brain, event_key, 'experiment_create', payload)
        if earlier is not None:
            return earlier
        self._bound_in(connection, brain, value, expected_context_generation)
        experiment_id = value['experiment_id']
        present = connection.execute(_SELECT_ONE, (experiment_id, brain)).fetchone()
        if present is None:
            self._insert(connection, brain, value)
            view = self._public(self._row(connection, brain, experiment_id))
        elif present['definition_hash'] == IM._hash(value):
            view = self._public(present)
        else:
            raise IM.ConflictError('experiment_identity_conflict')
        self.assets._event(connection, principal, event_key, 'experiment_create', payload, view)
        return view

    @staticmethod
    def _insert(connection, brain, value):
        busy = connection.execute(
            'SELECT 1 FROM improvement_experiments WHERE brain_id=? '
            "AND phase NOT IN ('completed','rejected','inconclusive','cancelled','stale')",
            (brain,),
        ).fetchone()
        if busy:
            raise IM.ConflictError('experiment_brain_busy')
        stamp = time.time()
        connection.execute(
            'INSERT INTO improvement_experiments(id,brain_id,context_id,target_id,'
            'definition_hash,definition_json,phase,generation,created_at,updated_at) '
            "VALUES(?,?,?,?,?,?,'proposed',1,?,?)",
            (
                value['experiment_id'],
                brain,
                value['context_id'],
                value['target_id'],
                IM._hash(value),
                IM._json(value),
                stamp,
                stamp,
            ),
        )

    def block(self, principal, experiment_id, blocker, *, expected_generation, event_key):
        """Park the experiment on a blocker the host saw; reading status never reruns preflight."""
        brain = _brain(principal)
        _identifier(experiment_id)
        _generation(expected_generation)
        blocker = IC._frozen(blocker)
        IC._fields(blocker, {'code', 'fingerprint'})
        code = blocker['code']
        if not (type(code) is str and code in _BLOCKERS):
            raise ValueError('invalid_experiment_blocker')
        IC._digest(blocker['fingerprint'])
        self._available()
        payload = {
            'experiment_id': experiment_id,
            'blocker': blocker,
            'expected_generation': expected_generation,
        }
        with self.store._Tx(self.store) as connection:
            earlier = self.assets._replay(connection, brain, event_key, 'experiment_block', payload)
            if earlier is not None:
                return earlier
            row = self._row(connection, brain, experiment_id)
            if _stale_for_change(row, expected_generation):
                raise IM.ConflictError('experiment_state_stale')
            # A second blocker keeps the phase saved by the first one.
            come_back_to = row['resume_from'] if row['phase'] == 'blocked' else row['phase']
            connection.execute(
                "UPDATE improvement_experiments SET phase='blocked',generation=generation+1,"
                'resume_from=?,blocker_json=?,blocker_hash=?,updated_at=? '
                'WHERE id=? AND brain_id=?',
                (
                    come_back_to,
                    IM._json(blocker),
                    IM._hash(blocker),
                    time.time(),
                    experiment_id,
                    brain,
                ),
            )
            return self._finish(
                connection, principal, brain, experiment_id, event_key, 'experiment_block', payload
            )

    def resume(
        self, principal, experiment_id, *, observed_fingerprint, expected_generation, event_key
    ):
        """Leave `blocked` after the host's preflight. The fingerprint is never taken from HTTP."""
        _brain(principal)
        _identifier(experiment_id)
        _generation(expected_generation)
        IC._digest(observed_fingerprint)
        self._available()
        with self.store._Tx(self.store) as connection:
            return self._resume_in(
                connection,
                principal,
                experiment_id,
                observed_fingerprint=observed_fingerprint,
                expected_generation=expected_generation,
                event_key=event_key,
            )

    def _resume_in(
        self,
        connection,
        principal,
        experiment_id,
        *,
        observed_fingerprint,
        expected_generation,
        event_key,
    ):
        IC.CaseStore(self.assets)._own_transaction(connection)
        brain = _brain(principal)
        payload = {
            'experiment_id': experiment_id,
            'observed_fingerprint': observed_fingerprint,
            'expected_generation': expected_generation,
        }
        earlier = self.assets._replay(connection, brain, event_key, 'experiment_resume', payload)
        if earlier is not None:
            return earlier
        row = self._row(connection, brain, experiment_id)
        if row['phase'] != 'blocked' or row['generation'] != expected_generation:
            raise IM.ConflictError('experiment_state_stale')
        blocker = json.loads(row['blocker_json'])
        if row['blocker_hash'] != IM._hash(blocker):
            raise IM.ConflictError('experiment_blocker_changed')
        if blocker['fingerprint'] == observed_fingerprint:
            raise IM.ConflictError('experiment_blocker_unchanged')
        stored = _definition(json.loads(row['definition_json']))
        self._bound_in(connection, brain, stored, stored['context_generation'])
        connection.execute(
            'UPDATE improvement_experiments SET phase=resume_from,generation=generation+1,'
            'resume_from=NULL,blocker_json=NULL,blocker_hash=NULL,updated_at=? '
            'WHERE id=? AND brain_id=?',
            (time.time(), experiment_id, brain),
        )
        return self._finish(
            connection, principal, brain, experiment_id, event_key, 'experiment_resume', payload
        )

    def begin_stop(self, principal, experiment_id, *, kind, reason, expected_generation, event_key):
        """Fence off further dispatch. Task6 drains real ownership before anything is final."""
        brain = _brain(principal)
        _identifier(experiment_id)
        _generation(expected_generation)
        kind_ok = type(kind) is str and kind in TERMINAL_PHASES
        if not (kind_ok and type(reason) is str and reason in _STOP_REASONS):
            raise ValueError('invalid_experiment_stop')
        self._available()
        payload = {
            'experiment_id': experiment_id,
            'kind': kind,
            'reason': reason,
            'expected_generation': expected_generation,
        }
        with self.store._Tx(self.store) as connection:
            earlier = self.assets._replay(connection, brain, event_key, 'experiment_stop', payload)
            if earlier is not None:
                return earlier
            row = self._row(connection, brain, experiment_id)
            if _stale_for_change(row, expected_generation):
                raise IM.ConflictError('experiment_state_stale')
            connection.execute(
                "UPDATE improvement_experiments SET phase='stopping',generation=generation+1,"
                'stop_kind=?,stop_event_key=?,stop_reason=?,updated_at=? '
                'WHERE id=? AND brain_id=?',
                (kind, event_key, reason, time.time(), experiment_id, brain),
            )
            return self._finish(
                connection, principal, brain, experiment_id, event_key, 'experiment_stop', payload
            )

    def get(self, principal, experiment_id):
        brain = _brain(principal)
        _identifier(experiment_id)
        self._available()
        with closing(self.store._conn()) as connection:
            return self._public(self._row(connection, brain, experiment_id))

    def list(self, principal, *, cursor=None, limit=50):
        brain = _brain(principal)
        if not (type(limit) is int and 0 < limit <= 100):
            raise ValueError('invalid_experiment_limit')
        if cursor is not None:
            _identifier(cursor)
        if IM._schema_version(self.store) < 5:
            return {'items': [], 'next_cursor': None}
        with closing(self.store._conn()) as connection:
            page = connection.execute(
                'SELECT * FROM improvement_experiments WHERE brain_id=? AND id>? '
                'ORDER BY id LIMIT ?',
                (brain, cursor or '', limit + 1),
            ).fetchall()
            items = [self._public(row) for row in page[:limit]]
        more = len(page) > limit
        return {'items': items, 'next_cursor': items[-1]['experiment_id'] if more else None}
