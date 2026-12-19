"""Composed (third-slot) skill drafts, stored through the existing encrypted candidate records.

These helpers run inside the compose publisher's own transaction and nowhere else. Normal
staging still has exactly two slots. A composed draft inherits no edit or semantic authority:
the proposal reader authenticates its whole history again every time it is read.
"""

from __future__ import annotations

import hashlib
import json
import secrets

import improvement_cases as IC
import improvement_store as IM
from improvement_blobs import AssetUnavailable
from improvement_compose_protocol import parse_compose_output
from improvement_generation_protocol import input_bytes
from improvement_operation_records import OperationRecords
from improvement_qualification_records import require_product_store
from improvement_skill_patch import validate_body_patch
from improvement_trial_records import _brain

# The composed draft always takes the slot after the two ordinary candidates.
_COMPOSED_SLOT = 3
# Columns a published composition must share with the candidate it produced.
_LINKED_COLUMNS = ('experiment_id', 'content_hash', 'patch_hash', 'provenance_hash')


def decisions_document(identifier, authorization, product, parsed):
    """The decisions record stored for a composition, tied to its operation and result."""
    report = product['report']
    return {
        'version': 1,
        'kind': 'compose_decisions',
        'composition_id': identifier,
        'input_hash': authorization['input_hash'],
        'basis_hash': authorization['basis_hash'],
        'operation_id': product['row']['id'],
        'result_id': product['record']['id'],
        'artifact_hash': report['artifact']['hash'],
        'output': parsed['output'],
    }


def _composed_provenance(state, observed, patch, checked, refs, composition_id):
    context = state['context']
    return {
        'version': 2,
        'context_id': context['id'],
        'experiment_id': context['experiment_id'],
        'target_id': patch['target_id'],
        'base_revision_id': patch['base_revision_id'],
        'before_hash': patch['before_hash'],
        'after_hash': checked['content_hash'],
        'patch_hash': checked['patch_hash'],
        'ordinal': _COMPOSED_SLOT,
        'source_authority_hash': observed['source_authority_hash'],
        'context_generation': state['grant']['generation'],
        'authority_id': None,
        'authority_generation': None,
        'owner_request_event': None,
        'evidence_refs': refs,
        'semantic_status': 'unreviewed',
        'reference_inventory': checked['reference_inventory'],
        'dependency_status': 'unresolved',
        'composition_id': composition_id,
    }


def prepare(
    authoring,
    connection,
    principal,
    state,
    observed,
    raw,
    parsed,
    *,
    composition_id,
    event_key,
    stamp,
):
    """Check a parsed compose output against the current target and write its blobs.

    Returns the candidate row to insert later with `insert`; nothing is inserted here.
    """
    IC.CaseStore(authoring.assets)._own_transaction(connection)
    require_product_store(authoring.assets, principal, connection=connection)
    brain_id = _brain(principal)
    authoring._edit_open(connection, brain_id, state['context']['experiment_id'])
    authoring._guard(connection, principal, state, observed)
    proposed = parsed['output']['patch']
    target = state['target']
    scope = {
        'target_id': target['id'],
        'base_revision_id': target['current_revision_id'],
        'before_hash': target['source_hash'],
    }
    for name, wanted in scope.items():
        if proposed[name] != wanted:
            raise IM.ConflictError('composed_candidate_scope_changed')
    verified = validate_body_patch(raw, proposed, None)
    input_bytes(proposed)
    input_bytes({'content': verified['content'].decode('utf-8')})
    same_bytes = (
        verified['content'] == parsed['content']
        and verified['content_hash'] == parsed['content_hash']
    )
    if not same_bytes:
        raise AssetUnavailable('composed_candidate_bytes_changed')
    refs = authoring._evidence(connection, brain_id, state['context'], proposed['evidence_refs'])
    provenance = _composed_provenance(state, observed, proposed, verified, refs, composition_id)
    content_hash = authoring.blobs.write(brain_id, verified['content'])
    patch_hash = authoring.blobs.write(brain_id, input_bytes(proposed))
    provenance_hash = authoring.blobs.write(brain_id, input_bytes(provenance))
    if content_hash != verified['content_hash'] or patch_hash != verified['patch_hash']:
        raise AssetUnavailable('composed_candidate_publication_changed')
    context = state['context']
    return {
        'id': 'isc_' + secrets.token_hex(12),
        'brain_id': brain_id,
        'context_id': context['id'],
        'experiment_id': context['experiment_id'],
        'target_id': proposed['target_id'],
        'base_revision_id': proposed['base_revision_id'],
        'base_hash': proposed['before_hash'],
        'base_generation': target['generation'],
        'ordinal': _COMPOSED_SLOT,
        'content_hash': content_hash,
        'byte_size': verified['byte_size'],
        'patch_hash': patch_hash,
        'provenance_hash': provenance_hash,
        'authority_id': None,
        'authority_generation': None,
        'semantic_status': 'unreviewed',
        'owner_event_key': event_key,
        'created_at': stamp,
    }


def _composition(connection, brain, composition_id):
    return connection.execute(
        'SELECT * FROM improvement_compositions WHERE brain_id=? AND id=?',
        (brain, composition_id),
    ).fetchone()


def _links_candidate(composition, candidate):
    """The composition row published this candidate, with the same stored hashes."""
    return (
        composition is not None
        and composition['outcome'] == 'candidate'
        and composition['candidate_id'] == candidate['id']
        and all(composition[column] == candidate[column] for column in _LINKED_COLUMNS)
    )


def insert(authoring, connection, principal, composition_id, draft):
    """Insert a prepared draft into slot three once its composition has been published."""
    IC.CaseStore(authoring.assets)._own_transaction(connection)
    brain_id = _brain(principal)
    require_product_store(authoring.assets, principal, connection=connection)
    published = _composition(connection, brain_id, composition_id)
    linked = (
        published is not None
        and published['outcome'] == 'candidate'
        and draft['brain_id'] == brain_id
        and published['candidate_id'] == draft['id']
        and all(published[column] == draft[column] for column in _LINKED_COLUMNS)
    )
    if not linked:
        raise IM.ConflictError('composed_candidate_publication_required')
    taken = [
        row[0]
        for row in connection.execute(
            'SELECT ordinal FROM improvement_skill_candidates '
            'WHERE brain_id=? AND experiment_id=? ORDER BY ordinal',
            (brain_id, draft['experiment_id']),
        )
    ]
    if (
        taken != [1, 2]
        or draft['ordinal'] != _COMPOSED_SLOT
        or draft['authority_id'] is not None
        or draft['authority_generation'] is not None
    ):
        raise IM.ConflictError('composed_candidate_slots_changed')
    columns = tuple(draft)
    statement = 'INSERT INTO improvement_skill_candidates ({}) VALUES({})'.format(
        ','.join(columns), ','.join('?' * len(columns))
    )
    connection.execute(statement, tuple(draft.values()))
    stored = authoring.records._row(connection, brain_id, draft['id'])
    return authoring.records._public(connection, stored)


def _canonical_blob(authoring, brain, digest):
    """A JSON object blob that must be byte-for-byte in canonical form."""
    stored = authoring.blobs.read(brain, digest)
    document = json.loads(stored)
    if type(document) is dict and IM._json(document).encode('utf-8') == stored:
        return document
    raise AssetUnavailable('composed_provenance_blob_changed')


def _by_id(connection, table, brain, identifier):
    return connection.execute(
        f'SELECT * FROM {table} WHERE brain_id=? AND id=?', (brain, identifier)
    ).fetchone()


def _operation_matches(operation, result, request, composition, candidate, authorization):
    return (
        operation['kind'] == 'compose'
        and operation['status'] == 'completed'
        and operation['experiment_id'] == composition['experiment_id']
        and operation['context_id'] == candidate['context_id']
        and operation['input_hash'] == composition['input_hash']
        and request['compose_authorization_id'] == authorization['id']
        and request['definition_hash'] == authorization['definition_hash']
        and result['operation_id'] == operation['id']
        and result['attempt'] == operation['attempt']
        and result['blob_hash'] == composition['output_hash']
    )


def _report_matches(report, result, operation):
    return (
        report.get('version') == 2
        and IM._hash(report) == result['result_hash']
        and report.get('operation_id') == operation['id']
        and report.get('attempt') == operation['attempt']
        and report.get('request_hash') == operation['request_hash']
    )


def _inputs_match(data, basis, candidate, composition, definition_hash):
    return (
        data.get('context_id') == candidate['context_id']
        and data.get('definition_hash') == definition_hash
        and basis.get('experiment_id') == composition['experiment_id']
        and basis.get('definition_hash') == definition_hash
    )


def _event_matches(event, composition, operation, result, candidate):
    return (
        type(event) is dict
        and event.get('composition_id') == composition['id']
        and event.get('operation_id') == operation['id']
        and event.get('result_id') == result['id']
        and event.get('status') == 'candidate_staged'
        and [entry.get('candidate_id') for entry in event.get('candidates', [])]
        == [candidate['id']]
    )


def _call_matches(attempt, call, configuration, report):
    return (
        attempt['status'] == 'completed'
        and attempt['engine_at'] is not None
        and call['status'] == 'ok'
        and call['engine'] == configuration['provider']
        and call['model'] == configuration['model']
        and attempt['materialization_hash'] == report['materialization_hash']
        and attempt['result_json'] == IM._json(report)
    )


def read_provenance(authoring, connection, principal, candidate, provenance, patch, after):
    """Re-prove a composed candidate's frozen lineage, on top of the caller's live source guard.

    Raises AssetUnavailable at the first link that no longer holds; returns nothing.
    """
    from improvement_compose_permissions import ComposePermissions, _permission_metadata
    from improvement_operation_results import OperationResults
    from improvement_operation_execution import OperationExecution
    from improvement_trial_records import HostContextRecords
    from improvement_role_workflow import _product_checks

    brain_id = _brain(principal)
    require_product_store(authoring.assets, principal, connection=connection)
    composition = _composition(connection, brain_id, provenance['composition_id'])
    if (
        not _links_candidate(composition, candidate)
        or candidate['authority_id'] is not None
        or candidate['authority_generation'] is not None
    ):
        raise AssetUnavailable('composed_provenance_link_changed')

    authorization = ComposePermissions._row(connection, brain_id, composition['authorization_id'])
    permission = _permission_metadata(authoring.assets, connection, authorization)
    permission_kept = authorization['context_id'] == candidate['context_id'] and all(
        authorization[column] == composition[column]
        for column in ('experiment_id', 'input_hash', 'basis_hash')
    )
    if not permission_kept:
        raise AssetUnavailable('composed_provenance_permission_changed')

    operation = _by_id(connection, 'improvement_operations', brain_id, composition['operation_id'])
    result = _by_id(connection, 'improvement_operation_results', brain_id, composition['result_id'])
    if None in (operation, result):
        raise AssetUnavailable('composed_provenance_result_unavailable')
    OperationRecords._public(operation)
    operation_request = json.loads(operation['request_json'])
    if not _operation_matches(
        operation, result, operation_request, composition, candidate, authorization
    ):
        raise AssetUnavailable('composed_provenance_result_changed')

    # Go through the real result reader (native observations and encrypted decisions
    # included): a stored passing report on its own does not prove the history is intact.
    report = OperationResults.read_stored(
        authoring.assets, principal, operation['id'], operation['attempt']
    )
    if not _report_matches(report, result, operation):
        raise AssetUnavailable('composed_provenance_report_changed')
    _product_checks(report)

    context = _by_id(connection, 'improvement_trial_contexts', brain_id, operation['context_id'])
    engine_config = HostContextRecords(authoring.assets)._decode(context)['engine_config']
    stored_artifact = report['artifact']
    output_bytes = authoring.blobs.read(brain_id, stored_artifact['blob_hash'])
    artifact_intact = (
        hashlib.sha256(output_bytes).hexdigest() == stored_artifact['hash']
        and len(output_bytes) == stored_artifact['byte_size']
    )
    if not artifact_intact:
        raise AssetUnavailable('composed_provenance_artifact_changed')

    definition_hash = authorization['definition_hash']
    data = _canonical_blob(authoring, brain_id, composition['input_hash'])
    basis = _canonical_blob(authoring, brain_id, composition['basis_hash'])
    if not _inputs_match(data, basis, candidate, composition, definition_hash):
        raise AssetUnavailable('composed_provenance_input_changed')

    parsed = parse_compose_output(output_bytes.decode('utf-8'), data)
    product = {'row': dict(operation), 'record': dict(result), 'report': report}
    expected_decisions = decisions_document(composition['id'], permission, product, parsed)
    decisions_kept = (
        composition['decisions_hash'] == composition['decisions_blob_hash']
        and _canonical_blob(authoring, brain_id, composition['decisions_blob_hash'])
        == expected_decisions
        and not parsed['keep_base']
        and parsed['content'] == after
        and parsed['output']['patch'] == patch
    )
    if not decisions_kept:
        raise AssetUnavailable('composed_provenance_decisions_changed')

    event = authoring.assets._replay(
        connection,
        brain_id,
        candidate['owner_event_key'],
        'compose_generate',
        {
            'authorization_id': composition['authorization_id'],
            'expected_generation': permission['experiment_generation'],
        },
    )
    if not _event_matches(event, composition, operation, result, candidate):
        raise AssetUnavailable('composed_provenance_publication_changed')

    # Bind the role call through the real binder now that every encrypted observation has
    # been read. Token or cost figures that arrive later grant no new execution authority,
    # so the usage row is not compared as a whole.
    final_attempt = OperationExecution._attempt(connection, operation)
    role_call = OperationExecution.bound_call(connection, operation, final_attempt)
    if not _call_matches(final_attempt, role_call, engine_config, report):
        raise AssetUnavailable('composed_provenance_call_changed')
    require_product_store(authoring.assets, principal, connection=connection)
