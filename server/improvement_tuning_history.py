"""Check the sealed preparation history already on record, without rebuilding any model input.

`sealed_history` returns what the preparation stage stored for one experiment (the preparation
row, its single completion event, the result links and attempts, and the per-trial evidence) after
proving that every piece still matches what was sealed."""

import json

import improvement_store
from improvement_trial_records import _brain

_COMPLETION_KEYS = frozenset(
    ('experiment_id', 'preparation_id', 'schedule_hash', 'phase', 'generation', 'result_refs')
)
_TRIAL_KEY = 'trial_id=? AND brain_id=? AND attempt=?'


def _conflict(code: str):
    return improvement_store.ConflictError(code)


def _sealed_completion(connection, brain: str, experiment_id) -> dict:
    """The experiment's preparation_complete event; recorded more than once it must not differ."""
    events = connection.execute(
        'SELECT result_json FROM improvement_events WHERE brain_id=? '
        "AND operation='preparation_complete' ORDER BY id",
        (brain,),
    )
    decoded = (json.loads(event[0]) for event in events)
    matching = [event for event in decoded if event.get('experiment_id') == experiment_id]
    if not matching or any(event != matching[0] for event in matching[1:]):
        raise _conflict('improver_preparation_unsealed')
    return matching[0]


def _result_refs(links) -> list:
    refs = []
    for link in links:
        ref = {
            'trial_id': link['trial_id'],
            'attempt': link['current_attempt'],
            'request_hash': link['request_hash'],
        }
        ref.update(json.loads(link['result_json']))
        refs.append(ref)
    return refs


def _completion_matches(completion: dict, preparation, refs: list, generation: int) -> bool:
    if set(completion) != _COMPLETION_KEYS:
        return False
    sealed_generation = completion['generation']
    return (
        completion['preparation_id'] == preparation['id']
        and completion['schedule_hash'] == preparation['schedule_hash']
        and completion['phase'] == 'proposing'
        and type(sealed_generation) is int
        and 1 <= sealed_generation <= generation
        and completion['result_refs'] == refs
    )


def _trial_evidence(connection, brain: str, ref: dict) -> dict:
    """The observation trace plus the artifacts and receipts rows of one sealed trial attempt."""
    key = (ref['trial_id'], brain, ref['attempt'])
    observations = connection.execute(
        f'SELECT * FROM improvement_trial_observations WHERE {_TRIAL_KEY} ORDER BY sequence', key
    )
    evidence = {'trace': list(map(dict, observations))}
    for table in ('artifacts', 'receipts'):
        found = connection.execute(
            f'SELECT * FROM improvement_trial_{table} WHERE {_TRIAL_KEY}', key
        ).fetchone()
        evidence[table] = None if found is None else dict(found)
    return evidence


def sealed_history(inputs, connection, principal, experiment_id, generation):
    from improvement_improver_inputs import ImproverInputs
    from improvement_experiment_protocol import definition

    if type(inputs) is not ImproverInputs:
        raise TypeError('concrete_improver_inputs_required')
    brain = _brain(principal)
    records = inputs.plans.records
    experiment = records._row(connection, brain, experiment_id)
    records._public(experiment)
    current = type(generation) is int and experiment['generation'] == generation
    if not current:
        raise _conflict('experiment_state_stale')
    spec = definition(json.loads(experiment['definition_json']))
    records._bound_in(connection, brain, spec, spec['context_generation'])
    preparation = connection.execute(
        'SELECT * FROM improvement_preparations WHERE experiment_id=? AND brain_id=?',
        (experiment_id, brain),
    ).fetchone()
    if preparation is None:
        raise _conflict('improver_preparation_incomplete')
    links, attempts = inputs.preparation._completion_snapshot(connection, brain, preparation)[:2]
    completion = _sealed_completion(connection, brain, experiment_id)
    refs = _result_refs(links)
    if not _completion_matches(completion, preparation, refs, generation):
        raise _conflict('improver_sealed_results_changed')
    return {
        'preparation': dict(preparation),
        'completion': completion,
        'links': links,
        'attempts': attempts,
        'evidence': [_trial_evidence(connection, brain, ref) for ref in refs],
    }
