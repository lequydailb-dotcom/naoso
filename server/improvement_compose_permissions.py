"""Owner consent to one compose run, and read-only checks of what it still covers.

A consent row is written once and stays tied to its M0 history; only the grant
beside it can later be revoked. Nothing in this module starts an operation or a
model, and nothing here hands out edit or activation rights.

Live checks recompute the existing full input-basis hash rather than copying the
trial ledger into a second store of authority. The single experiment-generation
step tolerated here is the host's own, taken when it records an authenticated
compose operation."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import improvement_store as IM
from improvement_blobs import AssetUnavailable
from improvement_compose_inputs import ComposeInputs
from improvement_compose_protocol import render_compose_input
from improvement_experiment_protocol import _digest
from improvement_experiments import _generation, _identifier
from improvement_generation_protocol import input_bytes
from improvement_operation_schema import assert_installed
from improvement_qualification_records import require_product_store
from improvement_trial_records import _brain

# The exact key set a compose_authorize event stores as its result.
_META = {
    'authorization_id',
    'experiment_id',
    'context_id',
    'input_hash',
    'basis_hash',
    'guard_blob_hash',
    'experiment_generation',
    'generation',
    'status',
}

# Phases in which an experiment can still take compose work.
_OPEN_PHASES = ('probing', 'comparing')

# Schema versions readable here; from 9 on the operation tables exist too.
_READABLE_SCHEMAS = frozenset(range(8, 18))
_SCHEMAS_WITH_OPERATIONS = frozenset(range(9, 18))

# Error codes used at several call sites.
_HISTORY_CHANGED = 'compose_permission_history_changed'
_OUTCOME_CHANGED = 'compose_outcome_history_changed'
_PUBLICATION_CHANGED = 'compose_publication_history_changed'
_CONTROL_CHANGED = 'compose_control_history_changed'
_REVOKED = 'compose_permission_revoked'

_COMPOSITION_COLUMNS = (
    'experiment_id',
    'authorization_id',
    'operation_id',
    'result_id',
    'input_hash',
    'basis_hash',
    'output_hash',
    'decisions_hash',
    'outcome',
    'candidate_id',
    'created_at',
)
_DEFINITION_COPIED = (
    'contract_id',
    'case_set_id',
    'base_bundle_id',
    'repeat_policy',
    'timeout_seconds',
)
_CANDIDATE_REF = ('id', 'content_hash', 'patch_hash', 'provenance_hash')
_REPORT_REF = ('id', 'report_hash', 'publication_id')
_GUARD_KEYS = {'version', 'kind', 'experiment', 'input_hash', 'basis_hash'}


def _require(ok, code, kind=None):
    """Raise `kind(code)`, a ConflictError unless another type is given, when `ok` is false."""
    if not ok:
        raise (kind or IM.ConflictError)(code)


# These modules import this one (directly or through others), so their classes
# are looked up only when needed.


def _experiment_records():
    from improvement_experiments import ExperimentRecords

    return ExperimentRecords


def _operation_records():
    from improvement_operation_records import OperationRecords

    return OperationRecords


def _composer_class():
    from improvement_compositions import ComposerService

    return ComposerService


def _events_naming(db, brain_id, operation, field, value):
    """Up to two events of `operation` whose stored result has `value` under `field`.

    Two rows are enough to tell a single match from an ambiguous history."""
    return db.execute(
        'SELECT * FROM improvement_events WHERE brain_id=? AND operation=? '
        'AND json_extract(result_json,?)=? LIMIT 2',
        (brain_id, operation, '$.' + field, value),
    ).fetchall()


def _by_id(db, table, identifier, brain_id):
    # `table` is always one of this module's literal table names.
    return db.execute(
        f'SELECT * FROM {table} WHERE id=? AND brain_id=?', (identifier, brain_id)
    ).fetchone()


def _permission_metadata(assets, connection, row):
    """Consent metadata of one authorization row, proven by its single compose_authorize event."""
    brain_id = row['brain_id']
    found = _events_naming(connection, brain_id, 'compose_authorize', 'authorization_id', row['id'])
    _require(len(found) == 1, 'compose_permission_history_unavailable', AssetUnavailable)
    event = found[0]
    recorded = json.loads(event['result_json'])
    _require(type(recorded) is dict and set(recorded) == _META, _HISTORY_CHANGED, AssetUnavailable)
    _generation(recorded['experiment_generation'])
    _digest(recorded['input_hash'])
    _digest(recorded['basis_hash'])
    _digest(recorded['guard_blob_hash'])
    as_granted = {
        'authorization_id': row['id'],
        'experiment_id': row['experiment_id'],
        'context_id': row['context_id'],
        'input_hash': row['input_hash'],
        'basis_hash': row['basis_hash'],
        'generation': 1,
        'status': 'active',
    }
    faithful = all(recorded.get(name) == want for name, want in as_granted.items())
    _require(faithful and event['actor'] == row['actor'], _HISTORY_CHANGED, AssetUnavailable)
    replayed = assets._replay(
        connection,
        brain_id,
        event['event_key'],
        'compose_authorize',
        {
            'experiment_id': row['experiment_id'],
            'expected_generation': recorded['experiment_generation'],
        },
    )
    _require(replayed == recorded, _HISTORY_CHANGED, AssetUnavailable)
    # Revocation moves the grant on, so report the grant's live values.
    live = dict(recorded)
    live['generation'] = row['generation']
    live['status'] = row['status']
    return live


def _check_creation(db, assets, brain_id, request, operation, experiment, generation):
    """The stored operation must equal the caller's row and have been created exactly once,
    by an authenticated operation_create made at experiment generation `generation`."""
    stored = _by_id(db, 'improvement_operations', operation['id'], brain_id)
    _require(
        stored is not None
        and dict(stored) == dict(operation)
        and json.loads(stored['request_json']) == request,
        'compose_operation_changed',
    )
    at_creation = {
        **_operation_records()._public(stored),
        'status': 'pending',
        'generation': 1,
        'attempt': 0,
    }
    creations = _events_naming(db, brain_id, 'operation_create', 'operation_id', stored['id'])
    proven = False
    if len(creations) == 1:
        creation = {
            'request': request,
            'input_blob_hash': stored['input_blob_hash'],
            'expected_generation': generation,
        }
        replayed = assets._replay(
            db, brain_id, creations[0]['event_key'], 'operation_create', creation
        )
        proven = replayed == at_creation and experiment['updated_at'] == stored['created_at']
    _require(proven, 'compose_operation_history_changed')


def operation_permission(connection, assets, principal, request, *, operation=None):
    """SQL-only admission of a compose operation, shared with the real metadata owner.

    It does not guard sources or blobs: the concrete host must still call
    `current`. A caller-made operation row and an ambiguous creation history are
    both refused."""
    from improvement_operation_protocol import operation_request

    request = operation_request(request)
    _require(request['kind'] == 'compose', 'compose_operation_required', ValueError)
    brain_id = _brain(principal)
    require_product_store(assets, principal, connection=connection)
    grant = ComposePermissions._row(connection, brain_id, request['compose_authorization_id'])
    metadata = _permission_metadata(assets, connection, grant)
    _require(grant['status'] == 'active' and grant['generation'] == 1, _REVOKED, PermissionError)
    _require(
        all(
            request[name] == grant[name]
            for name in ('experiment_id', 'context_id', 'definition_hash', 'input_hash')
        ),
        'compose_operation_permission_changed',
    )
    experiment = _by_id(connection, 'improvement_experiments', grant['experiment_id'], brain_id)
    _require(experiment is not None, 'compose_experiment_unavailable', PermissionError)
    wanted_generation = metadata['experiment_generation']
    if operation is not None:
        _check_creation(
            connection, assets, brain_id, request, operation, experiment, wanted_generation
        )
        # Recording the operation advanced the experiment by one step.
        wanted_generation += 1
    _require(
        experiment['generation'] == wanted_generation
        and experiment['phase'] in _OPEN_PHASES
        and experiment['context_id'] == grant['context_id']
        and experiment['definition_hash'] == grant['definition_hash'],
        'compose_operation_state_changed',
    )
    return grant, metadata


class ComposePermissions:
    """Compose consent of the owner: grant, revoke, inspect and re-check it live."""

    def __init__(self, plans, *, owner=None):
        if owner is not None:
            composer = _composer_class()
            if type(owner) is not composer or owner.plans is not plans:
                raise TypeError('concrete_compose_owner_required')
        self._composer = owner
        self.inputs = ComposeInputs(plans)
        self.plans = plans
        self.assets = plans.assets
        self.store = plans.store
        self.blobs = plans.blobs

    @classmethod
    def from_existing(cls, assets):
        """A view for metadata and revocation only: no plans, host, migrations or blob reads."""
        if type(assets) is not IM.ImprovementStore:
            raise TypeError('concrete_compose_store_required')
        view = cls.__new__(cls)
        view.plans = view.inputs = view._composer = None
        view.assets = assets
        view.store = assets.store
        view.blobs = assets.blobs
        return view

    def _require_live(self):
        """Live work needs real plans and inputs, and an open composer when one was given."""
        from improvement_comparison_plans import ExperimentPlans

        _require(
            type(self.plans) is ExperimentPlans and type(self.inputs) is ComposeInputs,
            'compose_live_authority_unavailable',
            PermissionError,
        )
        if self._composer is not None:
            self._composer._open()

    def _has_compose_tables(self):
        return IM._schema_version(self.store) >= 8

    def _require_schema(self):
        _require(self._has_compose_tables(), 'compose_permission_unavailable', PermissionError)

    def scope(self, principal, experiment_id, authorization_id=None):
        """Check the experiment (and authorization) path before any live workflow or native
        verifier gets to run."""
        records = _experiment_records()
        brain_id = _brain(principal)
        _identifier(experiment_id)
        records(self.assets)._available()
        with closing(self.store._conn()) as db:
            records._public(records._row(db, brain_id, experiment_id))
            if authorization_id is None:
                return
            _identifier(authorization_id)
            self._require_schema()
            grant = self._row(db, brain_id, authorization_id)
            _require(
                grant['experiment_id'] == experiment_id,
                'experiment_compose_permission_unavailable',
                PermissionError,
            )

    # Answering a repeated owner control from history.

    def _earlier_result(self, db, brain_id, control, event_key, event, request, ids):
        """What an identical earlier control returned, or None when there was none."""
        experiment_id, authorization_id = ids
        earlier = self.assets._replay(db, brain_id, event_key, event, request)
        if earlier is None:
            return None
        if control == 'compose-authorize':
            earlier = self._metadata(db, self._row(db, brain_id, earlier['authorization_id']))
        _require(earlier.get('experiment_id') == experiment_id, _CONTROL_CHANGED)
        _require(
            authorization_id is None or earlier.get('authorization_id') == authorization_id,
            _CONTROL_CHANGED,
        )
        return earlier

    def _recorded_start(self, db, brain_id, event_key, request, ids):
        """A compose start already saved for this control, reported as recorded, or None."""
        experiment_id, authorization_id = ids
        start_key = _composer_class()._start_key(brain_id, event_key)
        started = self.assets._replay(db, brain_id, start_key, 'compose_generate_start', request)
        if started is None:
            return None
        stored = _by_id(db, 'improvement_operations', started['operation_id'], brain_id)
        _require(stored is not None, 'compose_operation_unavailable', PermissionError)
        public = _operation_records()._public(stored)
        stored_request = json.loads(stored['request_json'])
        _require(
            public['experiment_id'] == experiment_id
            and public['kind'] == 'compose'
            and stored_request['compose_authorization_id'] == authorization_id
            and started['authorization_id'] == authorization_id
            and started['experiment_id'] == experiment_id,
            _CONTROL_CHANGED,
        )
        return {**started, 'status': 'operation_recorded', 'operation_status': stored['status']}

    def replay_control(self, principal, experiment_id, operation, data):
        """Answer a saved owner control from history alone: no host, source, writer or new
        dispatch. Returns (True, saved) on a hit, else (False, None) once new work may start."""
        if operation not in ('compose', 'compose-authorize', 'compose-preview'):
            raise ValueError('invalid_experiment_control')
        composing = operation == 'compose'
        authorization_id = data.get('authorization_id') if composing else None
        self.scope(principal, experiment_id, authorization_id)
        self._require_schema()
        brain_id = _brain(principal)
        generation = data['expected_generation']
        ids = (experiment_id, authorization_id)
        with closing(self.store._conn()) as db:
            experiment = _experiment_records()._row(db, brain_id, experiment_id)
            consent = None
            if composing:
                consent = self._metadata(db, self._row(db, brain_id, authorization_id))
                event = 'compose_generate'
                request = {'authorization_id': authorization_id, 'expected_generation': generation}
            else:
                event = 'compose_authorize'
                request = {'experiment_id': experiment_id, 'expected_generation': generation}
            if operation != 'compose-preview':
                earlier = self._earlier_result(
                    db, brain_id, operation, data['event_key'], event, request, ids
                )
                if earlier is not None:
                    return True, earlier
            if composing:
                started = self._recorded_start(db, brain_id, data['event_key'], request, ids)
                if started is not None:
                    return True, started
            # Finding no history must never let a closed or stale intent wake a live
            # factory; brand new work goes through every guard again.
            _require(experiment['phase'] in _OPEN_PHASES, 'experiment_stopping')
            _require(
                self.assets._policy(db, brain_id)['mode'] != 'off',
                'improvement_disabled',
                PermissionError,
            )
            if consent is not None:
                _require(
                    consent['status'] == 'active' and consent['generation'] == 1,
                    _REVOKED,
                    PermissionError,
                )
                _require(
                    consent['experiment_generation'] == generation,
                    'compose_permission_generation_changed',
                )
            _require(experiment['generation'] == generation, 'experiment_state_stale')
            return False, None

    # Read-only views.

    def policy(self, principal, experiment_id):
        records = _experiment_records()
        self.scope(principal, experiment_id)
        with closing(self.store._conn()) as db:
            stored = records._row(db, _brain(principal), experiment_id)
            definition_hash = records._public(stored)['definition_hash']
            definition = json.loads(stored['definition_json'])
            tests = definition['decision_policy']['multiple_tests']
            view = {
                'experiment_id': experiment_id,
                'definition_hash': definition_hash,
                'multiple_tests': tests,
                'candidate_policy': (
                    'two_proposals_and_one_compose' if tests == 3 else 'two_proposals'
                ),
            }
            for name in _DEFINITION_COPIED:
                view[name] = definition[name]
            view['native_capability'] = 'unknown'
            view['business_proof'] = False
            return view

    def _publication(self, db, brain_id, experiment_id, stored):
        """One composition row, proven by its single compose_generate event."""
        consent = self._metadata(db, self._row(db, brain_id, stored['authorization_id']))
        published = _events_naming(db, brain_id, 'compose_generate', 'composition_id', stored['id'])
        _require(len(published) == 1, _PUBLICATION_CHANGED)
        saved = self.assets._replay(
            db,
            brain_id,
            published[0]['event_key'],
            'compose_generate',
            {
                'authorization_id': stored['authorization_id'],
                'expected_generation': consent['experiment_generation'],
            },
        )
        kept = stored['outcome'] == 'keep_base'
        _require(
            bool(saved)
            and saved.get('experiment_id') == experiment_id
            and saved.get('operation_id') == stored['operation_id']
            and saved.get('result_id') == stored['result_id']
            and saved.get('composition_id') == stored['id']
            and saved.get('status') == ('keep_base' if kept else 'candidate_staged'),
            _PUBLICATION_CHANGED,
        )
        reference = {'composition_id': stored['id']}
        for column in _COMPOSITION_COLUMNS:
            reference[column] = stored[column]
        reference['authority_status'] = 'not_checked'
        reference['business_proof'] = False
        return reference

    def compositions(self, principal, experiment_id):
        """Immutable publication references, at most one, never decrypted evidence."""
        self.scope(principal, experiment_id)
        if not self._has_compose_tables():
            return []
        brain_id = _brain(principal)
        with closing(self.store._conn()) as db:
            published = db.execute(
                'SELECT * FROM improvement_compositions '
                'WHERE experiment_id=? AND brain_id=? LIMIT 2',
                (experiment_id, brain_id),
            ).fetchall()
            _require(len(published) <= 1, _PUBLICATION_CHANGED)
            return [self._publication(db, brain_id, experiment_id, item) for item in published]

    def _final_status(self, db, brain_id, final, start_key, request, expected, publications):
        """Status and publication proven by the final compose_generate event."""
        final_key = final['event_key']
        saved = self.assets._replay(db, brain_id, final_key, 'compose_generate', request)
        _require(start_key == _composer_class()._start_key(brain_id, final_key), _OUTCOME_CHANGED)
        _require(
            all(
                saved.get(name) == expected[name]
                for name in ('authorization_id', 'experiment_id', 'operation_id')
            ),
            _OUTCOME_CHANGED,
        )
        status = saved.get('status')
        if status in ('keep_base', 'candidate_staged'):
            single = len(publications) == 1
            _require(
                single and publications[0]['composition_id'] == saved.get('composition_id'),
                _OUTCOME_CHANGED,
            )
            return status, publications[0]
        # Anything else must be a clean failure that published nothing.
        _require(
            status in ('invalid_output', 'native_incomplete')
            and saved.get('candidates') == []
            and not publications,
            _OUTCOME_CHANGED,
        )
        return status, None

    def _outcome(self, db, brain_id, experiment_id, stored, events, publications):
        """The one compose disposition: its start, and its end once there is one."""
        public = _operation_records()._public(stored)
        stored_request = json.loads(stored['request_json'])
        grant = self._row(db, brain_id, stored_request['compose_authorization_id'])
        consent = self._metadata(db, grant)
        _require(
            consent['experiment_id'] == experiment_id
            and consent['context_id'] == public['context_id']
            and consent['input_hash'] == public['input_hash']
            and stored_request['definition_hash'] == grant['definition_hash'],
            _OUTCOME_CHANGED,
        )
        request = {
            'authorization_id': consent['authorization_id'],
            'expected_generation': consent['experiment_generation'],
        }
        starts = [item for item in events if item['operation'] == 'compose_generate_start']
        finals = [item for item in events if item['operation'] == 'compose_generate']
        _require(len(starts) == 1 and len(finals) <= 1, _OUTCOME_CHANGED)
        start_key = starts[0]['event_key']
        expected = {
            'authorization_id': consent['authorization_id'],
            'experiment_id': experiment_id,
            'operation_id': public['operation_id'],
            'input_hash': public['input_hash'],
            'generation': consent['experiment_generation'] + 1,
        }
        started = self.assets._replay(db, brain_id, start_key, 'compose_generate_start', request)
        _require(started == expected, _OUTCOME_CHANGED)
        if finals:
            status, publication = self._final_status(
                db, brain_id, finals[0], start_key, request, expected, publications
            )
        else:
            _require(not publications, _OUTCOME_CHANGED)
            status, publication = 'operation_recorded', None
        shown = publication or {}
        return {
            'experiment_id': experiment_id,
            'authorization_id': consent['authorization_id'],
            'authorization_status': consent['status'],
            'authorization_generation': consent['generation'],
            'operation_id': public['operation_id'],
            'operation_status': public['status'],
            'status': status,
            'input_hash': consent['input_hash'],
            'basis_hash': consent['basis_hash'],
            'composition_id': shown.get('composition_id'),
            'result_id': shown.get('result_id'),
            'candidate_id': shown.get('candidate_id'),
            'authority_status': 'not_checked',
            'business_proof': False,
        }

    def outcomes(self, principal, experiment_id):
        """The recorded compose disposition, a start without publication included.

        Only authenticated events and role metadata are read. A saved start is
        history: it is neither leave to resume nor a sign of a live owner."""
        self.scope(principal, experiment_id)
        if not self._has_compose_tables():
            return []
        brain_id = _brain(principal)
        publications = self.compositions(principal, experiment_id)
        with closing(self.store._conn()) as db:
            operations = db.execute(
                'SELECT * FROM improvement_operations '
                "WHERE brain_id=? AND experiment_id=? AND kind='compose' LIMIT 2",
                (brain_id, experiment_id),
            ).fetchall()
            events = db.execute(
                'SELECT * FROM improvement_events WHERE brain_id=? '
                "AND operation IN ('compose_generate_start','compose_generate') "
                "AND json_extract(result_json,'$.experiment_id')=? LIMIT 3",
                (brain_id, experiment_id),
            ).fetchall()
            _require(len(operations) <= 1 and len(events) <= 2, _OUTCOME_CHANGED)
            if not operations:
                _require(not events and not publications, _OUTCOME_CHANGED)
                return []
            outcome = self._outcome(
                db, brain_id, experiment_id, operations[0], events, publications
            )
            return [outcome]

    # Preview.

    def preview(self, principal, experiment_id, *, expected_generation, event_key):
        self._require_live()
        self.scope(principal, experiment_id)
        brain_id = _brain(principal)
        request = {'experiment_id': experiment_id, 'expected_generation': expected_generation}
        with closing(self.store._conn()) as db:
            # Replaying first refuses a key already used for a different request.
            self.assets._replay(db, brain_id, event_key, 'compose_preview', request)
        built = self.inputs.build(principal, experiment_id, expected_generation=expected_generation)
        basis = self._load(brain_id, built['basis_hash'])
        shown = {
            'experiment_id': experiment_id,
            'generation': expected_generation,
            'input_hash': built['input_hash'],
            'basis_hash': built['basis_hash'],
            'candidate_refs': basis['candidate_refs'],
            'tuning_refs': basis['report_refs'],
            'native_capability': 'unknown',
            'business_proof': False,
        }
        with self.store._Tx(self.store) as db:
            snapshot = self._capture(db, principal, experiment_id, expected_generation)
            observed, _content = self.plans.authoring.observe(
                principal, snapshot['authoring']['target']
            )
            _require(
                self._authority_hash(snapshot) == basis['authority_snapshot_hash']
                and observed['source_authority_hash'] == basis['source_authority_hash'],
                'compose_preview_changed',
            )
            self._fence(db, principal, snapshot, observed)
            earlier = self.assets._replay(db, brain_id, event_key, 'compose_preview', request)
            _require(earlier is None or earlier == shown, 'compose_preview_changed')
            self._require_live()
            if earlier is None:
                self.assets._event(db, principal, event_key, 'compose_preview', request, shown)
            self.inputs._fence(db, principal, snapshot)
        return shown

    # Storage.

    def _connection(self, connection):
        """Accept only a plain connection to this store's own database file, at a schema
        version this module can read."""
        if type(connection) is not sqlite3.Connection:
            raise TypeError('concrete_compose_connection_required')
        attached = connection.execute('PRAGMA database_list').fetchall()
        _require(len(attached) == 1, 'compose_connection_mismatch', ValueError)
        schema_name, file_name = attached[0][1], attached[0][2]
        _require(
            schema_name == 'main'
            and bool(file_name)
            and Path(file_name).resolve() == self.store.path.resolve(),
            'compose_connection_mismatch',
            ValueError,
        )
        found = connection.execute('SELECT version FROM improvement_schema WHERE id=1').fetchone()
        _require(
            bool(found) and found[0] in _READABLE_SCHEMAS,
            'unsupported_improvement_schema',
            IM.SchemaError,
        )
        if found[0] in _SCHEMAS_WITH_OPERATIONS:
            assert_installed(connection)

    @staticmethod
    def _row(connection, brain, identifier):
        joined = connection.execute(
            'SELECT a.*,g.generation,g.status '
            'FROM improvement_compose_authorizations a '
            'JOIN improvement_compose_grants g '
            'ON g.authorization_id=a.id AND g.brain_id=a.brain_id '
            'WHERE a.id=? AND a.brain_id=?',
            (identifier, brain),
        ).fetchone()
        _require(joined is not None, 'compose_permission_unavailable', PermissionError)
        return dict(joined)

    def _metadata(self, db, grant):
        return _permission_metadata(self.assets, db, grant)

    def get(self, principal, authorization_id):
        brain_id = _brain(principal)
        _identifier(authorization_id)
        self._require_schema()
        with closing(self.store._conn()) as db:
            return self._metadata(db, self._row(db, brain_id, authorization_id))

    def list(self, principal, experiment_id):
        brain_id = _brain(principal)
        _identifier(experiment_id)
        self.scope(principal, experiment_id)
        if not self._has_compose_tables():
            return []
        with closing(self.store._conn()) as db:
            # One past the cap, so an overflowing history is refused, not cut short.
            ids = [
                entry[0]
                for entry in db.execute(
                    'SELECT id FROM improvement_compose_authorizations '
                    'WHERE experiment_id=? AND brain_id=? ORDER BY created_at,id LIMIT 101',
                    (experiment_id, brain_id),
                )
            ]
            _require(len(ids) <= 100, 'compose_permission_history_bound')
            return [self._metadata(db, self._row(db, brain_id, each)) for each in ids]

    def revoke(self, principal, authorization_id, *, expected_generation, event_key):
        brain_id = _brain(principal)
        _identifier(authorization_id)
        _generation(expected_generation)
        self._require_schema()
        request = {'authorization_id': authorization_id, 'expected_generation': expected_generation}
        with self.store._Tx(self.store) as db:
            earlier = self.assets._replay(db, brain_id, event_key, 'compose_revoke', request)
            if earlier is not None:
                return earlier
            grant = self._row(db, brain_id, authorization_id)
            _require(
                grant['generation'] == expected_generation and grant['status'] == 'active',
                'compose_permission_stale',
            )
            db.execute(
                'UPDATE improvement_compose_grants '
                "SET generation=generation+1,status='revoked',revoked_at=? "
                'WHERE authorization_id=? AND brain_id=?',
                (time.time(), authorization_id, brain_id),
            )
            revoked = self._metadata(db, self._row(db, brain_id, authorization_id))
            self.assets._event(db, principal, event_key, 'compose_revoke', request, revoked)
            return revoked

    # The live authority snapshot.

    def _capture(self, db, principal, experiment_id, generation):
        self._require_live()
        snapshot = self.inputs._snapshot(db, principal, experiment_id, generation)
        definition = snapshot['prepared'][0]
        for comparison in snapshot['comparisons']:
            # Remember which policy each comparison is being checked under.
            comparison['policy'] = self.inputs.reports._policy(definition)
        return snapshot

    @staticmethod
    def _authority_hash(snapshot):
        # Hash exactly what the producer hashed: the whole current SQL history, the
        # definition and its binding, without checker identities local to one process.
        definition = snapshot['prepared'][0]
        stable = {name: part for name, part in snapshot.items() if name != 'prepared'}
        stable['definition'] = definition
        stable['binding_hash'] = definition['binding_hash']
        return IM._hash(stable)

    def _load(self, brain_id, digest):
        """Read a blob that must hold one JSON object in canonical encoding."""
        _digest(digest)
        blob = self.blobs.read(brain_id, digest)
        try:
            document = json.loads(blob)
            canonical = type(document) is dict and IM._json(document).encode('utf-8') == blob
            _require(canonical, 'noncanonical_compose_permission_blob', ValueError)
        except (ValueError, UnicodeError, TypeError, RecursionError) as failure:
            raise AssetUnavailable('compose_permission_blob_unavailable') from failure
        return document

    def _input_history(self, db, brain_id, consent):
        """The compose_input event behind the consented input must still replay unchanged."""
        input_hash, basis_hash = consent['input_hash'], consent['basis_hash']
        request = {
            'experiment_id': consent['experiment_id'],
            'expected_generation': consent['experiment_generation'],
        }
        key = f'compose-input-{IM._hash([brain_id, request])}'
        replayed = self.assets._replay(db, brain_id, key, 'compose_input', request)
        _require(
            replayed
            == {
                'input_hash': input_hash,
                'basis_hash': basis_hash,
                'input_blob_hash': input_hash,
                'basis_blob_hash': basis_hash,
            },
            'compose_authorized_input_unavailable',
            AssetUnavailable,
        )

    def _links(self, grant, consent, guard, basis, data, snapshot, observed, content):
        """Guard, basis, input data and baseline must all still describe the live snapshot
        the consent was given for."""
        definition = snapshot['prepared'][0]
        _require(
            set(guard) == _GUARD_KEYS
            and type(guard['version']) is int
            and guard['version'] == 1
            and guard['kind'] == 'compose_permission_guard'
            and guard['experiment'] == snapshot['experiment']
            and guard['input_hash'] == grant['input_hash']
            and guard['basis_hash'] == grant['basis_hash'],
            'compose_permission_basis_changed',
        )
        wanted_basis = {
            'version': 1,
            'kind': 'compose_input_basis',
            'experiment_id': grant['experiment_id'],
            'context_id': grant['context_id'],
            'definition_hash': grant['definition_hash'],
            'generation': consent['experiment_generation'],
            'source_authority_hash': observed['source_authority_hash'],
            'authority_snapshot_hash': self._authority_hash(snapshot),
            'candidate_refs': [
                {name: candidate[name] for name in _CANDIDATE_REF}
                for candidate in snapshot['candidates']
            ],
            'report_refs': [
                {name: comparison['saved'][name] for name in _REPORT_REF}
                for comparison in snapshot['comparisons']
            ],
        }
        baseline_text = data.get('baseline', {}).get('content', '')
        _require(
            basis == wanted_basis
            and grant['definition_hash'] == IM._hash(definition)
            and grant['context_generation'] == definition['context_generation']
            and grant['policy_version'] == definition['policy_version']
            and data.get('experiment_id') == grant['experiment_id']
            and data.get('context_id') == grant['context_id']
            and data.get('definition_hash') == grant['definition_hash']
            and baseline_text.encode('utf-8') == content,
            'compose_authorized_input_changed',
        )
        render_compose_input(data)

    def _fence(self, db, principal, snapshot, observed):
        self.inputs._fence(db, principal, snapshot)
        definition = snapshot['prepared'][0]
        generation = snapshot['experiment']['generation']
        for comparison in snapshot['comparisons']:
            _require(
                self.inputs.reports._policy(definition) == comparison['policy'],
                'compose_policy_changed',
            )
            self.inputs.reports._guard(db, principal, comparison['metadata'], generation)
        self.plans.authoring._guard(db, principal, snapshot['authoring'], observed)
        self.inputs._fence(db, principal, snapshot)

    def current(self, connection, principal, authorization_id, *, operation=None):
        self._require_live()
        brain_id = _brain(principal)
        _identifier(authorization_id)
        self._connection(connection)
        require_product_store(self.assets, principal, connection=connection)
        assert_installed(connection)
        grant = self._row(connection, brain_id, authorization_id)
        _require(
            grant['status'] == 'active' and grant['generation'] == 1, _REVOKED, PermissionError
        )
        consent = self._metadata(connection, grant)
        generation = consent['experiment_generation']
        op_request = None
        if operation is not None:
            op_request = json.loads(operation['request_json'])
            _require(
                op_request.get('compose_authorization_id') == authorization_id,
                'compose_operation_permission_changed',
            )
            operation_permission(
                connection, self.assets, principal, op_request, operation=operation
            )
            generation += 1  # the operation's own creation took one step
        experiment_id = grant['experiment_id']
        snapshot = self._capture(connection, principal, experiment_id, generation)
        data = self._load(brain_id, consent['input_hash'])
        basis = self._load(brain_id, consent['basis_hash'])
        guard = self._load(brain_id, consent['guard_blob_hash'])
        self._input_history(connection, brain_id, consent)
        target = snapshot['authoring']['target']
        observed, content = self.plans.authoring.observe(principal, target)
        as_consented = snapshot
        if operation is not None:
            consented = guard.get('experiment')
            _require(
                type(consented) is dict
                and snapshot['experiment']
                == {**consented, 'generation': generation, 'updated_at': operation['created_at']},
                'compose_operation_experiment_changed',
            )
            as_consented = {**snapshot, 'experiment': consented}
        self._links(grant, consent, guard, basis, data, as_consented, observed, content)
        # A capture reads policy files; take the second one now so all of those reads are
        # done before the source guards and the closing SQL-only checks.
        repeat = self._capture(connection, principal, experiment_id, generation)
        _require(repeat == snapshot, 'compose_authority_changed')
        self._fence(connection, principal, snapshot, observed)
        self.inputs._fence(connection, principal, snapshot)
        # Past this point only SQL is consulted: no policy, blob or host reads.
        _require(
            self._row(connection, brain_id, authorization_id) == grant,
            'compose_permission_changed',
        )
        if operation is not None:
            operation_permission(
                connection, self.assets, principal, op_request, operation=operation
            )
        require_product_store(self.assets, principal, connection=connection)
        self._require_live()
        return {
            'authorization': consent,
            'data': data,
            'basis': basis,
            'prepared': snapshot['prepared'],
            'snapshot': snapshot,
        }

    # Granting consent.

    def _granted_before(self, db, brain_id, event_key, request):
        """Metadata of a consent already granted under this event key, or None."""
        earlier = self.assets._replay(db, brain_id, event_key, 'compose_authorize', request)
        if earlier is None:
            return None
        return self._metadata(db, self._row(db, brain_id, earlier['authorization_id']))

    def authorize(self, principal, experiment_id, *, expected_generation, event_key):
        self._require_live()
        brain_id = _brain(principal)
        _identifier(experiment_id)
        _generation(expected_generation)
        self._require_schema()
        require_product_store(self.assets, principal)
        request = {'experiment_id': experiment_id, 'expected_generation': expected_generation}
        with closing(self.store._conn()) as db:
            granted = self._granted_before(db, brain_id, event_key, request)
            if granted is not None:
                return granted
            assert_installed(db)
            snapshot = self._capture(db, principal, experiment_id, expected_generation)
            composed = db.execute(
                'SELECT 1 FROM improvement_operations '
                "WHERE experiment_id=? AND brain_id=? AND kind='compose'",
                (experiment_id, brain_id),
            ).fetchone()
            _require(not composed, 'compose_already_recorded')
        built = self.inputs.build(principal, experiment_id, expected_generation=expected_generation)
        input_hash, basis_hash = built['input_hash'], built['basis_hash']
        guard_hash = self.blobs.write(
            brain_id,
            input_bytes(
                {
                    'version': 1,
                    'kind': 'compose_permission_guard',
                    'experiment': snapshot['experiment'],
                    'input_hash': input_hash,
                    'basis_hash': basis_hash,
                }
            ),
        )
        definition = snapshot['prepared'][0]
        granted_at = time.time()
        with self.store._Tx(self.store) as db:
            granted = self._granted_before(db, brain_id, event_key, request)
            if granted is not None:
                return granted
            self.inputs._fence(db, principal, snapshot)
            self._require_live()
            new_id = f'icpa_{secrets.token_hex(12)}'
            db.execute(
                'INSERT INTO improvement_compose_authorizations VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (
                    new_id,
                    brain_id,
                    experiment_id,
                    definition['context_id'],
                    IM._hash(definition),
                    input_hash,
                    basis_hash,
                    definition['context_generation'],
                    definition['policy_version'],
                    principal.by,
                    granted_at,
                ),
            )
            db.execute(
                "INSERT INTO improvement_compose_grants VALUES(?,?,1,'active',NULL)",
                (new_id, brain_id),
            )
            consent = {
                'authorization_id': new_id,
                'experiment_id': experiment_id,
                'context_id': definition['context_id'],
                'input_hash': input_hash,
                'basis_hash': basis_hash,
                'guard_blob_hash': guard_hash,
                'experiment_generation': expected_generation,
                'generation': 1,
                'status': 'active',
            }
            self.assets._event(db, principal, event_key, 'compose_authorize', request, consent)
            return self.current(db, principal, new_id)['authorization']
