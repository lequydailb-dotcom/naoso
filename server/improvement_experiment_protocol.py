"""Pure validators for experiment data: fixed shapes, frozen copies, nothing live.

This module deliberately imports no host, trial, case store or engine code, so checking a
definition or a request can never reach a source or start any work.
"""

from __future__ import annotations

import re
import json
import math

from improvement_store import _json, _hash

_ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}')
_HASH = re.compile(r'[0-9a-f]{64}')

_DEFINITION_IDS = (
    'experiment_id',
    'context_id',
    'target_id',
    'base_revision_id',
    'base_bundle_id',
    'contract_id',
    'case_set_id',
)
_DEFINITION_HASHES = (
    'base_hash',
    'base_bundle_hash',
    'contract_hash',
    'case_set_hash',
    'baseline_context_hash',
    'binding_hash',
    'engine_config_hash',
    'grant_hash',
    'scope_hash',
)
_DEFINITION_COUNTERS = (('base_generation', 1), ('context_generation', 1), ('policy_version', 0))
_DEFINITION = {
    'version',
    *_DEFINITION_IDS,
    *_DEFINITION_HASHES,
    *(name for name, _ in _DEFINITION_COUNTERS),
    'repeat_policy',
    'timeout_seconds',
    'endpoint',
    'decision_policy',
    'evaluator',
    'evidence_class',
}
# How many repeats each repeat-policy kind requires.
_REPEATS_FOR_KIND = {'feasibility': 1, 'pilot': 2}

_LINEAGE_FIELDS = {
    'version',
    'context_id',
    'definition_hash',
    'comparison_id',
    'comparison_hash',
    'matrix_hash',
    'arm_ordinal',
    'arm_hash',
    'candidate_id',
    'pair_id',
    'cell_position',
}
_REQUEST_FIELDS = {
    'version',
    'pins',
    'case_set_id',
    'case_id',
    'variant',
    'repeat',
    'engine_config',
    'baseline_context_hash',
    'target_generations',
    'deadline_at',
    'lineage',
}
_PIN_FIELDS = {
    'experiment_id',
    'base_bundle_hash',
    'candidate_bundle_hash',
    'contract_hash',
    'case_set_hash',
    'engine_config_hash',
    'grant_hash',
    'scope_hash',
    'policy_version',
}
_ENGINE_FIELDS = {
    'version',
    'provider',
    'engine_id',
    'model',
    'reasoning',
    'cli_path',
    'cli_hash',
    'cli_version',
    'sdk_version',
    'profile_version',
    'profile_hash',
}
_PAIR_FIELDS = {'pair_id', 'case_id', 'repeat', 'first_variant'}
_VARIANTS = ('baseline', 'candidate')
_COMPARISON_ROW_KEYS = (
    'id',
    'experiment_id',
    'ordinal',
    'kind',
    'definition_hash',
    'arm_hash',
    'matrix_hash',
    'cell_count',
)

_MAX_DEFINITION_BYTES = 16384
_MAX_MATRIX_BYTES = 1048576
_MAX_REQUEST_BYTES = 65536


def _is_id(value):
    return type(value) is str and _ID.fullmatch(value) is not None


def _is_hash(value):
    return type(value) is str and _HASH.fullmatch(value) is not None


def _is_int(value, low, high):
    """An exact int (bool excluded) with low <= value <= high."""
    return type(value) is int and low <= value <= high


def _encoded_size(value):
    return len(_json(value).encode('utf-8'))


def _fields(value, fields):
    if type(value) is dict and set(value) == fields:
        return
    raise ValueError('invalid_experiment_definition')


def _check_repeat_policy(repeat):
    _fields(repeat, {'kind', 'repeats'})
    kind = repeat['kind']
    known = type(kind) is str and kind in _REPEATS_FOR_KIND
    if not known:
        raise ValueError('unsupported_experiment_repeat_policy')
    wanted = 1 if kind == 'feasibility' else 2
    if type(repeat['repeats']) is not int or repeat['repeats'] != wanted:
        raise ValueError('unsupported_experiment_repeat_policy')


def _check_endpoint(endpoint):
    _fields(endpoint, {'kind', 'criterion_id', 'direction'})
    supported = (
        endpoint['kind'] == 'binary_all_pass'
        and endpoint['direction'] == 'higher'
        and _is_id(endpoint['criterion_id'])
    )
    if not supported:
        raise ValueError('unsupported_experiment_endpoint')


def _check_decision_policy(policy):
    _fields(policy, {'id', 'version', 'multiple_tests'})
    supported = (
        policy['id'] == 'paired-skill-v1'
        and _is_int(policy['version'], 1, 1)
        and _is_int(policy['multiple_tests'], 1, 1000)
    )
    if not supported:
        raise ValueError('unsupported_experiment_decision_policy')


def _check_evaluator(evaluator):
    _fields(evaluator, {'id', 'version', 'hash'})

    def short_text(text):
        return type(text) is str and 0 < len(text) <= 128

    named = all(short_text(evaluator[key]) for key in ('id', 'version'))
    if not (named and _is_hash(evaluator['hash'])):
        raise ValueError('invalid_experiment_evaluator')


def definition(value):
    """Check the shape of an experiment definition and return a frozen copy.

    Passing this check is not authority over any live source or execution.
    """
    value = json.loads(_json(value))
    _fields(value, _DEFINITION)
    if not (_is_int(value['version'], 1, 1) and value['evidence_class'] == 'technical'):
        raise ValueError('unsupported_experiment_definition')
    if not all(_is_id(value[name]) for name in _DEFINITION_IDS):
        raise ValueError('invalid_experiment_definition')
    if not all(_is_hash(value[name]) for name in _DEFINITION_HASHES):
        raise ValueError('invalid_experiment_definition')
    for name, lowest in _DEFINITION_COUNTERS:
        if not _is_int(value[name], lowest, 2**63 - 1):
            raise ValueError('invalid_experiment_generation')
    _check_repeat_policy(value['repeat_policy'])
    if not _is_int(value['timeout_seconds'], 1, 300):
        raise ValueError('invalid_experiment_timeout')
    _check_endpoint(value['endpoint'])
    _check_decision_policy(value['decision_policy'])
    _check_evaluator(value['evaluator'])
    if _encoded_size(value) > _MAX_DEFINITION_BYTES:
        raise ValueError('experiment_definition_too_large')
    return value


def _matrix_inputs_ok(value, arm_hash, ordinal, kind, case_ids, case_seed):
    if not _is_hash(arm_hash):
        return False
    if not _is_int(ordinal, 1, 3):
        return False
    # The third arm only exists when the decision policy budgets for three tests.
    if ordinal == 3 and value['decision_policy']['multiple_tests'] < 3:
        return False
    if not (type(kind) is str and kind in ('tuning', 'final')):
        return False
    if type(case_seed) is not int:
        return False
    if type(case_ids) is not list or not 0 < len(case_ids) <= 1000:
        return False
    if not all(_is_id(item) for item in case_ids):
        return False
    return len(set(case_ids)) == len(case_ids)


def comparison_matrix(value, arm_hash, ordinal, kind, case_ids, case_seed):
    """The full schedule of one comparison, as metadata only.

    Each canonical pair holds two cells that run the two variants in opposite order.
    """
    value = definition(value)
    if not _matrix_inputs_ok(value, arm_hash, ordinal, kind, case_ids, case_seed):
        raise ValueError('invalid_comparison_matrix')
    definition_hash = _hash(value)
    seed = _hash(
        ['naota-comparison-schedule-v1', definition_hash, arm_hash, ordinal, kind, case_seed]
    )
    shuffled = sorted(case_ids, key=lambda case: (_hash([seed, case]), case))
    repeats = value['repeat_policy']['repeats']
    parity = int(seed[0], 16)
    pairs = []
    position = 0
    for case_id in shuffled:
        for repeat in range(1, repeats + 1):
            pairs.append(
                {
                    'pair_id': _hash(['naota-comparison-pair-v1', seed, case_id, repeat]),
                    'case_id': case_id,
                    'repeat': repeat,
                    'first_variant': _VARIANTS[(parity + position) % 2],
                }
            )
            position += 1
    matrix = {
        'version': 1,
        'experiment_id': value['experiment_id'],
        'definition_hash': definition_hash,
        'arm_hash': arm_hash,
        'ordinal': ordinal,
        'kind': kind,
        'case_set_id': value['case_set_id'],
        'case_set_hash': value['case_set_hash'],
        'repeat_policy': value['repeat_policy'],
        'schedule_seed': seed,
        'pairs': pairs,
    }
    if _encoded_size(matrix) > _MAX_MATRIX_BYTES:
        raise ValueError('comparison_matrix_too_large')
    return matrix


def _freeze(value):
    """A detached JSON copy of value; anything not plain JSON is rejected."""
    try:
        text = _json(value)
        return json.loads(text)
    except (TypeError, ValueError, RecursionError) as error:
        raise ValueError('invalid_experiment_protocol') from error


def _id(value):
    if not _is_id(value):
        raise ValueError('invalid_experiment_identity')


def _digest(value):
    if not _is_hash(value):
        raise ValueError('invalid_experiment_hash')


def validate_lineage(value):
    value = _freeze(value)
    _fields(value, _LINEAGE_FIELDS)
    for key in ('context_id', 'comparison_id', 'candidate_id'):
        _id(value[key])
    for key in ('definition_hash', 'comparison_hash', 'matrix_hash', 'arm_hash', 'pair_id'):
        _digest(value[key])
    well_formed = (
        _is_int(value['version'], 1, 1)
        and _is_int(value['arm_ordinal'], 1, 3)
        and _is_int(value['cell_position'], 0, 3999)
    )
    if not well_formed:
        raise ValueError('invalid_experiment_lineage')
    return value


def _check_engine(engine, expected_hash):
    _fields(engine, _ENGINE_FIELDS)
    if not _is_int(engine['version'], 1, 1):
        raise ValueError('invalid_experiment_engine')
    for key, text in engine.items():
        if key == 'version':
            continue
        if type(text) is not str or not 0 < len(text) <= 4096:
            raise ValueError('invalid_experiment_engine')
    _digest(engine['cli_hash'])
    _digest(engine['profile_hash'])
    supported = (
        engine['provider'] == 'anthropic-cli'
        and engine['engine_id'] == 'claude-sdk'
        and _hash(engine) == expected_hash
    )
    if not supported:
        raise ValueError('unsupported_experiment_engine')


def _check_targets(targets):
    if type(targets) is not dict or len(targets) != 1:
        raise ValueError('invalid_experiment_targets')
    for target_id, generation in targets.items():
        _id(target_id)
        if not _is_int(generation, 1, 2**63 - 1):
            raise ValueError('invalid_experiment_targets')


def validate_request_v2(value):
    """Shape and pin checks only; SQL, blob and source authorisation happen elsewhere."""
    request = _freeze(value)
    if type(request) is not dict:
        raise ValueError('invalid_experiment_request')
    keys = set(request)
    if keys != _REQUEST_FIELDS and keys != _REQUEST_FIELDS | {'qualification_id'}:
        raise ValueError('invalid_experiment_request')
    simple_ok = (
        _is_int(request['version'], 2, 2)
        and type(request['variant']) is str
        and request['variant'] in _VARIANTS
        and _is_int(request['repeat'], 1, 2)
    )
    if not simple_ok:
        raise ValueError('invalid_experiment_request')
    _id(request['case_set_id'])
    _id(request['case_id'])
    if 'qualification_id' in request:
        _id(request['qualification_id'])
    _digest(request['baseline_context_hash'])
    pins = request['pins']
    _fields(pins, _PIN_FIELDS)
    _id(pins['experiment_id'])
    for key in _PIN_FIELDS - {'experiment_id', 'policy_version'}:
        _digest(pins[key])
    if not _is_int(pins['policy_version'], 0, 2**63 - 1):
        raise ValueError('invalid_experiment_policy')
    lineage = validate_lineage(request['lineage'])
    if pins['candidate_bundle_hash'] != lineage['arm_hash']:
        raise ValueError('experiment_arm_pin_changed')
    _check_engine(request['engine_config'], pins['engine_config_hash'])
    _check_targets(request['target_generations'])
    deadline = request['deadline_at']
    usable = type(deadline) in (int, float) and math.isfinite(deadline) and deadline > 0
    if not usable:
        raise ValueError('invalid_experiment_deadline')
    if _encoded_size(request) > _MAX_REQUEST_BYTES:
        raise ValueError('experiment_request_too_large')
    return request


def matrix_cell(matrix, position):
    """The cell at position: its pair's fields plus the variant that cell runs."""
    if type(matrix) is not dict or type(matrix.get('pairs')) is not list:
        raise ValueError('invalid_comparison_cell')
    count = len(matrix['pairs'])
    if not 0 < count <= 2000 or not _is_int(position, 0, 2 * count - 1):
        raise ValueError('invalid_comparison_cell')
    pair = _freeze(matrix['pairs'][position // 2])
    _fields(pair, _PAIR_FIELDS)
    _digest(pair['pair_id'])
    _id(pair['case_id'])
    first = pair['first_variant']
    if not (_is_int(pair['repeat'], 1, 2) and type(first) is str and first in _VARIANTS):
        raise ValueError('invalid_comparison_cell')
    if position % 2:
        variant = 'baseline' if first == 'candidate' else 'candidate'
    else:
        variant = first
    cell = {key: pair[key] for key in ('pair_id', 'case_id', 'repeat')}
    cell['variant'] = variant
    return cell


def logical_key_v2(request):
    request = validate_request_v2(request)
    lineage = request['lineage']
    parts = ['improvement-trial-v2', request['pins']['experiment_id']]
    parts += [lineage[key] for key in ('comparison_id', 'comparison_hash', 'arm_hash', 'pair_id')]
    parts.append(lineage['cell_position'])
    parts += [request[key] for key in ('case_set_id', 'case_id', 'repeat', 'variant')]
    return _hash(parts)


def comparison_hash(row):
    return _hash({key: row[key] for key in _COMPARISON_ROW_KEYS})
