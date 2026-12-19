"""Build the concrete, linked tuning input of a view trial.

An A candidate is never installed as an M0 revision here; it is only handed to the solver."""

import json

import improvement_cases as IC
import improvement_store as IM
from improvement_sandbox import _manifest
from improvement_view_trial_protocol import validate_request_v4

_CONTRACT_QUERY = (
    'SELECT contract_json FROM improvement_contracts WHERE brain_id=? AND manifest_hash=?'
)


def _stored_contract(db, brain, contract_hash):
    found = db.execute(_CONTRACT_QUERY, (brain, contract_hash)).fetchone()
    return json.loads(found[0])


def _asset_entry(resolved):
    first = resolved.manifest['assets'][0]
    return {
        'id': first['id'],
        'path': first['canonical_ref'],
        'hash': first['content_hash'],
        'content': resolved.content.decode('utf-8'),
    }


def materialize_view(trials, db, trial_row, baseline_context, principal):
    request = validate_request_v4(json.loads(trial_row['request_json']))
    if request['baseline_context_hash'] != IM._hash(baseline_context):
        raise IM.ConflictError('trial_context_drift')
    from improvement_native_formats import input_version

    format_version = input_version(request['engine_config'], 'view')
    brain = trial_row['brain_id']
    trial_id = trial_row['id']

    def recheck():
        # Re-reads the live sources, meanings and grants for this trial.
        return trials._current(db, brain, request, trial_id=trial_id, principal=principal)

    case = recheck()
    resolved, _link = trials._views.resolve_request(
        principal, request, connection=db, require_link=True, trial_id=trial_id
    )
    pinned = request['pins']
    shown_contract = IC.public_contract(_stored_contract(db, brain, pinned['contract_hash']))
    bundle_pin = 'base_bundle_hash' if request['variant'] == 'baseline' else 'candidate_bundle_hash'
    assets = [_asset_entry(resolved)]
    solver_case = trials.cases._solver(db, brain, case)
    origin = 'qualification' if case['split'] == 'qualification' else 'trial'
    built = _manifest(
        {
            'version': format_version,
            'brain_id': brain,
            'bundle_hash': pinned[bundle_pin],
            'engine_config_hash': pinned['engine_config_hash'],
            'contract_hash': pinned['contract_hash'],
            'grant_hash': pinned['grant_hash'],
            'baseline_context': baseline_context,
            'public_contract': {'content': shown_contract, 'hash': IM._hash(shown_contract)},
            'assets': assets,
            'case': solver_case,
            'learning_origin': origin,
            'effective_view': request['view'],
        }
    )
    # The solver input was just decrypted, so prove the trial is still current before
    # returning; the caller records the exposure only once this check passes.
    recheck()
    return built
