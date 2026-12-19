"""Plain typed data for preparing a baseline; it grants no candidate and no execution."""

from math import isfinite

import improvement_experiment_protocol as experiment
import improvement_store as store
from improvement_execution_limits import MAX_PREPARATION_TRIALS

PINS = frozenset(
    'experiment_id base_bundle_hash contract_hash case_set_hash engine_config_hash grant_hash'
    ' scope_hash policy_version'.split()
)
_REQUEST_KEYS = frozenset(
    'version pins case_set_id case_id variant repeat engine_config baseline_context_hash'
    ' target_generations deadline_at preparation'.split()
)
_LINEAGE_KEYS = frozenset(
    'version context_id definition_hash preparation_id schedule_hash cell_position'.split()
)
_ENGINE_KEYS = frozenset(
    'version provider engine_id model reasoning cli_path cli_hash cli_version sdk_version'
    ' profile_version profile_hash'.split()
)
_MAX_CASES = 1000
_INT_LIMIT = 2**63
_MAX_ENGINE_TEXT = 4096
_MAX_REQUEST_BYTES = 65536


def _is_int(value) -> bool:
    return type(value) is int


def _unique_strings(items) -> bool:
    return (
        type(items) is list
        and 0 < len(items) <= _MAX_CASES
        and all(type(item) is str for item in items)
        and len(set(items)) == len(items)
    )


def preparation_schedule(value, case_ids, case_seed):
    frozen = experiment.definition(value)
    if not (_unique_strings(case_ids) and _is_int(case_seed)):
        raise ValueError('invalid_preparation_schedule')
    for case_id in case_ids:
        experiment._id(case_id)
    definition_hash = store._hash(frozen)
    seed = store._hash(['naota-preparation-schedule-v1', definition_hash, case_seed])
    shuffled = sorted(case_ids, key=lambda case_id: (store._hash([seed, case_id]), case_id))
    rounds = range(1, frozen['repeat_policy']['repeats'] + 1)
    return dict(
        version=1,
        experiment_id=frozen['experiment_id'],
        definition_hash=definition_hash,
        context_id=frozen['context_id'],
        case_set_id=frozen['case_set_id'],
        case_set_hash=frozen['case_set_hash'],
        repeat_policy=frozen['repeat_policy'],
        schedule_seed=seed,
        cells=[{'case_id': case_id, 'repeat': n} for case_id in shuffled for n in rounds],
    )


def _closed(record, keys, error):
    if type(record) is not dict or set(record) != keys:
        raise ValueError(error)


def _check_pins(pins):
    _closed(pins, PINS, 'invalid_preparation_pins')
    experiment._id(pins['experiment_id'])
    for name in PINS - {'experiment_id', 'policy_version'}:
        experiment._digest(pins[name])
    policy = pins['policy_version']
    if not (_is_int(policy) and 0 <= policy < _INT_LIMIT):
        raise ValueError('invalid_preparation_policy')


def _check_lineage(lineage):
    _closed(lineage, _LINEAGE_KEYS, 'invalid_preparation_lineage')
    position = lineage['cell_position']
    in_range = (
        _is_int(lineage['version'])
        and lineage['version'] == 1
        and _is_int(position)
        and 0 <= position < MAX_PREPARATION_TRIALS
    )
    if not in_range:
        raise ValueError('invalid_preparation_lineage')
    experiment._id(lineage['context_id'])
    experiment._id(lineage['preparation_id'])
    experiment._digest(lineage['definition_hash'])
    experiment._digest(lineage['schedule_hash'])


def _check_engine(engine, pinned_hash):
    _closed(engine, _ENGINE_KEYS, 'invalid_preparation_engine')
    texts = [child for name, child in engine.items() if name != 'version']
    sane = (
        _is_int(engine['version'])
        and engine['version'] == 1
        and all(type(child) is str and 0 < len(child) <= _MAX_ENGINE_TEXT for child in texts)
    )
    if not sane:
        raise ValueError('invalid_preparation_engine')
    experiment._digest(engine['cli_hash'])
    experiment._digest(engine['profile_hash'])
    # Only the Claude SDK engine prepares baselines, and only the exact pinned configuration.
    supported = (
        engine['provider'] == 'anthropic-cli'
        and engine['engine_id'] == 'claude-sdk'
        and store._hash(engine) == pinned_hash
    )
    if not supported:
        raise ValueError('unsupported_preparation_engine')


def _check_targets(targets):
    if type(targets) is not dict or len(targets) != 1:
        raise ValueError('invalid_preparation_targets')
    for target_id, generation in targets.items():
        experiment._id(target_id)
        if not (_is_int(generation) and 0 < generation < _INT_LIMIT):
            raise ValueError('invalid_preparation_targets')


def validate_preparation_request_v3(value):
    """The closed shape only; frozen SQL or blob lineage and live sources are checked elsewhere."""
    request = experiment._freeze(value)
    _closed(request, _REQUEST_KEYS, 'invalid_preparation_request')
    repeat = request['repeat']
    header = (
        _is_int(request['version'])
        and request['version'] == 3
        and request['variant'] == 'baseline'
        and _is_int(repeat)
        and repeat in (1, 2)
    )
    if not header:
        raise ValueError('invalid_preparation_request')
    experiment._id(request['case_set_id'])
    experiment._id(request['case_id'])
    experiment._digest(request['baseline_context_hash'])
    pins = request['pins']
    _check_pins(pins)
    _check_lineage(request['preparation'])
    _check_engine(request['engine_config'], pins['engine_config_hash'])
    _check_targets(request['target_generations'])
    deadline = request['deadline_at']
    if type(deadline) not in (int, float) or not (isfinite(deadline) and deadline > 0):
        raise ValueError('invalid_preparation_deadline')
    if len(store._json(request).encode('utf-8')) > _MAX_REQUEST_BYTES:
        raise ValueError('preparation_request_too_large')
    return request


def logical_key_v3(value):
    request = validate_preparation_request_v3(value)
    parts = ['improvement-trial-v3', request['pins']['experiment_id'], request['preparation']]
    parts += [request['case_set_id'], request['case_id'], request['repeat'], 'baseline']
    return store._hash(parts)
