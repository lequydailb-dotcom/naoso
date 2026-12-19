"""Owned selected-final claims in the existing CaseStore registry, never flags."""

import json
import secrets
import time

import improvement_store as IM
from improvement_cases import CaseStore
from improvement_comparison_plans import ExperimentPlans
from improvement_comparison_results import ComparisonResults
from improvement_experiments import _generation, _identifier
from improvement_trial_records import _brain
from improvement_views import EffectiveViews
from improvement_view_schema import assert_installed
from improvement_view_qualification_history import (
    OPERATION,
    families,
    load_qualification,
    pins_for,
    qualification_metadata,
    selection_rows,
)

# What the reservation event records, and what a replay must give back.
_RESULT_KEYS = (
    'comparison_id',
    'reservation_id',
    'binding_hash',
    'selection_hash',
    'pins_hash',
    'family_hash',
)

_ALIAS_SQL = (
    'SELECT 1 FROM improvement_case_families r JOIN improvement_case_families q'
    ' ON q.brain_id=r.brain_id AND q.fingerprint=r.fingerprint'
    ' WHERE r.brain_id=? AND r.case_set_id=?'
    " AND r.split='regression' AND q.split='qualification' LIMIT 1"
)
_LINK_SQL = (
    'SELECT * FROM improvement_view_qualification_links WHERE comparison_id=? AND brain_id=?'
)
_OWNED_SQL = (
    'SELECT fingerprint FROM improvement_qualification_claims'
    ' WHERE reservation_id=? AND brain_id=?'
)
_RESERVED_SQL = 'SELECT 1 FROM improvement_qualification WHERE brain_id=? AND case_set_id=?'
_CLAIMED_SQL = 'SELECT 1 FROM improvement_qualification_claims WHERE brain_id=? AND fingerprint=?'
_EXPOSED_SQL = 'SELECT 1 FROM improvement_case_exposures WHERE brain_id=? AND fingerprint=?'
_SOURCES_SQL = (
    'SELECT DISTINCT s.status,s.manifest_json FROM improvement_case_sources c'
    ' JOIN improvement_snapshots s ON s.id=c.snapshot_id AND s.brain_id=c.brain_id'
    ' WHERE c.case_set_id=? AND c.brain_id=?'
)
_CONSUME_SQL = (
    "UPDATE improvement_qualification SET status='consumed',consumed_at=?"
    " WHERE id=? AND brain_id=? AND status='reserved'"
)


def _event_payload(comparison_id, binding_hash, selection_hash):
    return {
        'comparison_id': comparison_id,
        'binding_hash': binding_hash,
        'selection_hash': selection_hash,
    }


def _insert(connection, table, record):
    columns = ','.join(record)
    marks = ','.join('?' * len(record))
    connection.execute(f'INSERT INTO {table} ({columns}) VALUES ({marks})', tuple(record.values()))


class ViewQualification:
    def __init__(self, plans, views):
        same_store = (
            type(plans) is ExperimentPlans
            and type(views) is EffectiveViews
            and views.plans is plans
            and views.assets is plans.assets
            and views.store is plans.store
        )
        if not same_store:
            raise TypeError('concrete_same_store_qualification_required')
        self.plans = plans
        self.views = views
        self.assets = plans.assets
        self.store = plans.store
        self.blobs = plans.blobs
        self.cases = plans.admission.trials.cases

    @staticmethod
    def _regression_aliases(connection, brain, case_set_id):
        """A qualification family that also sits in regression would leak the answer."""
        if connection.execute(_ALIAS_SQL, (brain, case_set_id)).fetchone():
            raise PermissionError('view_final_regression_qualification_alias')

    def _check_selected_reports(self, connection, principal, chosen):
        """Every saved tuning report must still be the latest and fully supported."""
        brain = _brain(principal)
        reader = ComparisonResults(self.plans)
        experiment_id = chosen['experiment']['id']
        chosen_ordinal = chosen['selection']['ordinal']
        for saved in chosen['reports']:
            latest = self.plans._latest_tuning_report(
                connection, brain, experiment_id, saved['ordinal']
            )
            if latest['id'] != saved['id'] or latest['report_hash'] != saved['report_hash']:
                raise IM.ConflictError('view_final_selection_reports_changed')
            described = reader._metadata(connection, brain, saved['comparison_id'])
            snapshot = reader._snapshot(connection, brain, described)
            report = reader.read(principal, saved['id'])
            refs, summary = reader._evidence(principal, described, snapshot)
            policy = reader._policy(described['definition'])
            supported = (
                report['policy'] == policy
                and saved['policy_hash'] == IM._hash(policy)
                and report['result_refs'] == refs
                and report['summary'] == summary
                and summary['complete'] is True
                and (saved['ordinal'] != chosen_ordinal or summary['selection_supported'] is True)
            )
            if not supported:
                raise PermissionError('view_final_selection_evidence_unavailable')

    def preview(self, connection, principal, comparison_id, *, expected_generation):
        brain = _brain(principal)
        _identifier(comparison_id)
        _generation(expected_generation)
        assert_installed(connection)
        chosen = selection_rows(connection, brain, comparison_id)
        if chosen['experiment']['generation'] != expected_generation:
            raise IM.ConflictError('experiment_state_stale')
        # Grant, source and meaning are proven before any selected report is decrypted.
        self.views.load_current(principal, comparison_id, 'baseline')
        self._regression_aliases(connection, brain, chosen['definition']['case_set_id'])
        self._check_selected_reports(connection, principal, chosen)
        if selection_rows(connection, brain, comparison_id) != chosen:
            raise IM.ConflictError('view_final_selection_changed')
        # Capture the current view again, after every selected result and artifact read.
        self.views.load_current(principal, comparison_id, 'baseline')
        return chosen

    def _replay_reservation(
        self, connection, brain, comparison_id, link, chosen, pins, binding, tokens
    ):
        """An earlier reservation is reused only if every recorded hash still matches."""
        claim = self.cases._row(
            connection, 'improvement_qualification', brain, link['reservation_id']
        )
        owned = sorted(row[0] for row in connection.execute(_OWNED_SQL, (claim['id'], brain)))
        unchanged = (
            link['selection_hash'] == chosen['selection_hash']
            and link['binding_hash'] == binding['binding_hash']
            and link['family_hash'] == IM._hash(tokens)
            and owned == tokens
            and claim['pins_json'] == IM._json(pins)
            and claim['pins_hash'] == IM._hash(pins)
            and claim['status'] in ('reserved', 'consumed')
        )
        if not unchanged:
            raise IM.ConflictError('view_qualification_changed')
        payload = _event_payload(comparison_id, binding['binding_hash'], chosen['selection_hash'])
        recorded = self.assets._replay(
            connection, brain, link['reservation_event_key'], OPERATION, payload
        )
        if recorded != {key: link[key] for key in _RESULT_KEYS}:
            raise PermissionError('view_qualification_event_unavailable')
        return claim['id']

    @staticmethod
    def _require_unclaimed(connection, brain, tokens):
        for token in tokens:
            taken = (
                connection.execute(_CLAIMED_SQL, (brain, token)).fetchone()
                or connection.execute(_EXPOSED_SQL, (brain, token)).fetchone()
            )
            if taken:
                raise IM.ConflictError('qualification_family_unavailable')

    @staticmethod
    def _require_current_sources(connection, brain, case_set_id, grant_hash):
        for source in connection.execute(_SOURCES_SQL, (case_set_id, brain)):
            fresh = (
                source['status'] == 'sufficient'
                and json.loads(source['manifest_json'])['grant_hash'] == grant_hash
            )
            if not fresh:
                raise IM.ConflictError('stale_source_grant')

    def _reserve_in(self, connection, principal, comparison_id, *, expected_generation):
        self.cases._own_transaction(connection)
        brain = _brain(principal)
        chosen = self.preview(
            connection, principal, comparison_id, expected_generation=expected_generation
        )
        definition = chosen['definition']
        pins = pins_for(chosen)
        binding = self.views._metadata(connection, brain, comparison_id)
        case_set_id = definition['case_set_id']
        tokens = families(connection, brain, case_set_id)
        prior = connection.execute(_LINK_SQL, (comparison_id, brain)).fetchone()
        if prior is not None:
            return self._replay_reservation(
                connection, brain, comparison_id, prior, chosen, pins, binding, tokens
            )
        if connection.execute(_RESERVED_SQL, (brain, case_set_id)).fetchone():
            raise IM.ConflictError('qualification_already_reserved')
        self.cases._enabled(connection, brain)
        self._require_unclaimed(connection, brain, tokens)
        self._require_current_sources(connection, brain, case_set_id, pins['grant_hash'])
        reservation_id = 'iq_' + secrets.token_hex(12)
        created = time.time()
        pins_hash = IM._hash(pins)
        connection.execute(
            'INSERT INTO improvement_qualification VALUES(?,?,?,?,?,?,?,?)',
            (
                reservation_id,
                brain,
                case_set_id,
                pins_hash,
                IM._json(pins),
                'reserved',
                created,
                None,
            ),
        )
        connection.executemany(
            'INSERT INTO improvement_qualification_claims VALUES(?,?,?)',
            [(brain, token, reservation_id) for token in tokens],
        )
        event_key = 'view-final-qualification-' + IM._hash([brain, comparison_id])
        record = {
            'comparison_id': comparison_id,
            'brain_id': brain,
            'experiment_id': definition['experiment_id'],
            'reservation_id': reservation_id,
            'case_set_id': case_set_id,
            'candidate_id': chosen['arm']['candidate_id'],
            'selection_event_key': chosen['selection']['event_key'],
            'reservation_event_key': event_key,
            'selection_hash': chosen['selection_hash'],
            'binding_hash': binding['binding_hash'],
            'pins_hash': pins_hash,
            'family_hash': IM._hash(tokens),
            'created_at': created,
        }
        _insert(connection, 'improvement_view_qualification_links', record)
        payload = _event_payload(comparison_id, record['binding_hash'], record['selection_hash'])
        outcome = {key: record[key] for key in _RESULT_KEYS}
        self.assets._event(connection, principal, event_key, OPERATION, payload, outcome)
        return reservation_id

    def validate_current(self, connection, principal, request, proof):
        comparison_id = proof['comparison']['id']
        brain = _brain(principal)
        experiment = self.plans.records._row(connection, brain, request['pins']['experiment_id'])
        chosen = self.preview(
            connection, principal, comparison_id, expected_generation=experiment['generation']
        )
        loaded = load_qualification(connection, brain, request, proof, blobs=self.blobs)
        if loaded['selection'] != chosen:
            raise IM.ConflictError('view_final_selection_changed')
        return loaded

    def consume_in(self, connection, principal, request):
        self.cases._own_transaction(connection)
        brain = _brain(principal)
        link, claim = qualification_metadata(connection, brain, request)
        case = CaseStore._case(None, connection, brain, request['case_set_id'], request['case_id'])
        usable = case['split'] == 'qualification' and request.get('qualification_id') == claim['id']
        if not usable:
            raise PermissionError('view_qualification_consumption_unavailable')
        if claim['status'] == 'reserved':
            connection.execute(_CONSUME_SQL, (time.time(), claim['id'], brain))
        return link['reservation_id']
