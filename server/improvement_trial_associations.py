"""Owner case imports, done atomically and tied to a real host context and a fixed contract.

An association event is history that never changes; it is not a live permission on the source.
Reading one neither warms sources nor migrates stores, and dispatch still has to check the host's
authority again on its own.
"""

from __future__ import annotations

import json
from contextlib import closing

import improvement_cases as IC
import improvement_store as IM
from improvement_evaluation import EVALUATOR_PIN
from improvement_trial_file_sources import BrainFileFixtures
from improvement_trial_host import HostContextStore, _brain
from improvement_trial_sources import authorize_case

_OPERATION = 'owner_trial_case_set'
_FIELDS = {
    'context_id',
    'experiment_id',
    'contract_id',
    'contract_hash',
    'case_set_id',
    'manifest_hash',
    'counts',
    'grant_hash',
}
_CASE_FIELDS = {'id', 'family_key', 'split', 'task', 'snapshot_ids', 'answer'}
# Criteria whose verdict comes from a checker registered on the host.
_CHECKER_KINDS = {'host_checker', 'command_ok'}
_CHECKER_SHAPE = {'version', 'hash', 'check'}
_MAX_CASES = 1000


def _valid_id(value) -> bool:
    return isinstance(value, str) and bool(IC._ID.fullmatch(value))


def _association(connection, brain, case_set_id):
    """The single association recorded for `case_set_id`, or None; two that disagree conflict."""
    found = None
    events = connection.execute(
        'SELECT result_json FROM improvement_events WHERE brain_id=? AND operation=? ORDER BY id',
        (brain, _OPERATION),
    )
    for (encoded,) in events:
        entry = json.loads(encoded)
        IC._fields(entry, _FIELDS)
        if entry['case_set_id'] != case_set_id:
            continue
        if found is not None and entry != found:
            raise IM.ConflictError('trial_case_set_association_conflict')
        found = entry
    return found


def _stored_hash_holds(row, body_column) -> bool:
    return IM._hash(json.loads(row[body_column])) == row['manifest_hash']


def read_association(assets, principal, case_set_id):
    """Historical metadata only: no private answers, no source capture, no claim on today's
    grant."""
    brain = _brain(principal)
    if not _valid_id(case_set_id):
        raise ValueError('invalid_trial_case_set_id')
    if IM._schema_version(assets.store) < 3:
        raise PermissionError('trial_case_set_unassociated')
    with closing(assets.store._conn()) as connection:
        meta = _association(connection, brain, case_set_id)
        if meta is None:
            raise PermissionError('trial_case_set_unassociated')
        case_set = IC.CaseStore._row(connection, 'improvement_case_sets', brain, case_set_id)
        contract = IC.CaseStore._row(
            connection, 'improvement_contracts', brain, meta['contract_id']
        )
        context = HostContextStore._row(connection, brain, meta['experiment_id'])
        intact = (
            case_set['manifest_hash'] == meta['manifest_hash']
            and _stored_hash_holds(case_set, 'manifest_json')
            and contract['manifest_hash'] == meta['contract_hash']
            and _stored_hash_holds(contract, 'contract_json')
            and context['id'] == meta['context_id']
            and context['grant_hash'] == meta['grant_hash']
        )
        if not intact:
            raise IM.ConflictError('trial_case_set_association_changed')
        return meta


def _same_authority(first, second) -> bool:
    # Each is (context row, binding, contract hash, checker refs) from `_authority`.
    return (
        second[0]['id'] == first[0]['id']
        and second[1] == first[1]
        and second[2] == first[2]
        and second[3] == first[3]
    )


class TrialCaseAssociations:
    def __init__(self, host, *, checker_registry=None):
        if type(host) is not HostContextStore:
            raise TypeError('concrete_trial_association_host_required')
        if type(host.fixture_observer) is not BrainFileFixtures:
            raise TypeError('concrete_trial_association_host_required')
        self.host = host
        self.assets = host.assets
        self.store = host.store
        self.cases = IC.CaseStore(self.assets)
        self.registry = checker_registry if checker_registry is not None else {}
        if type(self.registry) is not dict:
            raise ValueError('invalid_trial_checker_registry')

    def get(self, principal, case_set_id):
        return read_association(self.assets, principal, case_set_id)

    def _checker_ready(self, pin) -> bool:
        checker = self.registry.get(pin['checker_id'])
        if type(checker) is not dict or set(checker) != _CHECKER_SHAPE:
            return False
        if checker['version'] != pin['version'] or checker['hash'] != pin['hash']:
            return False
        return callable(checker['check'])

    def _contract(self, connection, brain, contract_id):
        row = self.cases._row(connection, 'improvement_contracts', brain, contract_id)
        body = json.loads(row['contract_json'])
        IC._contract(body)
        if IM._hash(body) != row['manifest_hash']:
            raise IM.ConflictError('trial_contract_changed')
        if body['evaluator'] != EVALUATOR_PIN:
            raise PermissionError('trial_contract_evaluator_unavailable')
        checkers = set()
        for criterion in body['criteria']:
            if criterion['kind'] not in _CHECKER_KINDS:
                continue
            pin = criterion['config']
            if not self._checker_ready(pin):
                raise PermissionError('trial_contract_checker_unavailable')
            checkers.add(pin['checker_id'])
        return row['manifest_hash'], sorted(checkers)

    def _authority(self, connection, principal, experiment_id, contract_id):
        host = self.host
        first_source = host._decode(host._row(connection, _brain(principal), experiment_id))[
            'scope'
        ]['source_refs'][0]
        row, binding = host._snapshot_binding(connection, principal, experiment_id, first_source)
        contract_hash, refs = self._contract(connection, row['brain_id'], contract_id)
        return row, binding, contract_hash, refs

    def _authorize_cases(self, connection, brain, cases, imported, row, binding):
        pins = {'case_set_hash': imported['manifest_hash'], 'grant_hash': row['grant_hash']}
        baseline = binding['capture']['baseline_context']['content']
        for case in cases:
            grant = {'case_set_id': imported['case_set_id'], 'case_id': case['id'], 'pins': pins}
            authorize_case(
                connection,
                brain,
                grant,
                binding['fixture_inventory'],
                blobs=self.host.blobs,
                baseline_content=baseline,
            )

    def create(self, principal, experiment_id, contract_id, cases, seed, *, event_key):
        brain = _brain(principal)
        if not (_valid_id(experiment_id) and _valid_id(contract_id)):
            raise ValueError('invalid_trial_association_request')
        cases = IC._frozen(cases)
        sized = isinstance(cases, list) and 1 <= len(cases) <= _MAX_CASES
        if not sized or type(seed) is not int:
            raise ValueError('invalid_trial_cases')
        for case in cases:
            IC._fields(case, _CASE_FIELDS)
        if IM._schema_version(self.store) < 3:
            raise PermissionError('trial_context_unavailable')
        payload = dict(
            experiment_id=experiment_id,
            contract_id=contract_id,
            seed=seed,
            cases_hash=IM._hash(cases),
        )
        assets = self.assets

        # First pass, read only: replay a finished request, else take the authority to pin.
        with closing(self.store._conn()) as connection:
            self.host._row(connection, brain, experiment_id)
            earlier = assets._replay(connection, brain, event_key, _OPERATION, payload)
            if earlier is not None:
                return earlier
            pinned = self._authority(connection, principal, experiment_id, contract_id)
        row, binding, contract_hash, refs = pinned
        self.host._snapshot_observe(principal, binding)
        inner_key = 'owner-cases-' + IM._hash([experiment_id, contract_id, event_key])

        # Second pass, in one transaction: the authority must not have moved in between.
        with self.store._Tx(self.store) as connection:
            earlier = assets._replay(connection, brain, event_key, _OPERATION, payload)
            if earlier is not None:
                return earlier
            now = self._authority(connection, principal, experiment_id, contract_id)
            if not _same_authority(pinned, now):
                raise IM.ConflictError('trial_case_set_authority_changed')
            tagged = [dict(case, evaluator_refs=refs) for case in cases]
            imported, created = self.cases._put_case_set_in(
                connection, principal, tagged, seed, event_key=inner_key
            )
            prior = _association(connection, brain, imported['case_set_id'])
            metadata = dict(imported)
            metadata.update(
                context_id=row['id'],
                experiment_id=experiment_id,
                contract_id=contract_id,
                contract_hash=contract_hash,
                grant_hash=row['grant_hash'],
            )
            if prior is None and not created:
                raise PermissionError('trial_case_set_unassociated')
            if prior is not None and prior != metadata:
                raise IM.ConflictError('trial_case_set_association_conflict')
            self._authorize_cases(connection, brain, cases, imported, row, binding)
            self.host._snapshot_observe(principal, binding)
            final = self._authority(connection, principal, experiment_id, contract_id)
            if not _same_authority(pinned, final):
                raise IM.ConflictError('trial_case_set_authority_changed')
            assets._event(connection, principal, event_key, _OPERATION, payload, metadata)
            return metadata
