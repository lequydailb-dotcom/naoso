"""The closed set of owner controls on an experiment. Runtime pins and schedule positions belong to the host."""

import improvement_cases as IC
from improvement_experiments import _generation, _identifier
from improvement_trial_requests import TrialRequestError, _json_tree

_GEN = 'expected_generation'
_ONLY_GENERATION = frozenset((_GEN,))
_BY_COMPARISON = frozenset(('comparison_id', _GEN))
_BY_CANDIDATE = frozenset(('candidate_id', _GEN))
_BY_AUTHORIZATION = frozenset(('authorization_id', _GEN))

# controls that only move the propose / review / compose workflow forward
WORKFLOW_CONTROLS = frozenset(
    (
        'preparation-freeze',
        'preparation-next',
        'preparation-complete',
        'propose',
        'semantic-review',
        'semantic-arbitrate',
        'semantic-evidence',
        'compose-preview',
        'compose-authorize',
        'compose',
        'compose-revoke',
    )
)

# accepted fields per control, besides event_key which every control carries
_FIELDS = {
    'create': {
        'experiment_id',
        'contract_id',
        'case_set_id',
        'base_bundle_id',
        'expected_context_generation',
        'repeat_policy',
        'timeout_seconds',
    },
    'bind': {'candidate_id', 'authority_id', _GEN},
    'freeze': {'ordinal', 'kind', _GEN},
    'select': {'choice', 'ordinal', _GEN},
    'recover': set(),
    'semantic-arbitrate': {
        'candidate_id',
        'receipt_id',
        _GEN,
        'expected_binding_hash',
        'verdict',
        'reason',
    },
}
for _control in ('next', 'report', 'view-freeze', 'view-evidence'):
    _FIELDS[_control] = set(_BY_COMPARISON)
for _control in ('semantic-review', 'semantic-evidence'):
    _FIELDS[_control] = set(_BY_CANDIDATE)
for _control in ('compose', 'compose-revoke'):
    _FIELDS[_control] = set(_BY_AUTHORIZATION)
for _control in (
    'cancel',
    'resume',
    'preparation-freeze',
    'preparation-next',
    'preparation-complete',
    'propose',
    'compose-preview',
    'compose-authorize',
):
    _FIELDS[_control] = set(_ONLY_GENERATION)
del _control

_IDENTIFIER_FIELDS = (
    'experiment_id',
    'contract_id',
    'case_set_id',
    'base_bundle_id',
    'candidate_id',
    'authority_id',
    'comparison_id',
    'receipt_id',
    'authorization_id',
)
_GENERATION_FIELDS = (_GEN, 'expected_context_generation')
_ONLY_CANDIDATE_POLICY = 'two_proposals_and_one_compose'
_ORDINALS = (1, 2, 3)


def _text_in(value, allowed) -> bool:
    return type(value) is str and value in allowed


def _ordinal(value) -> bool:
    return type(value) is int and value in _ORDINALS


def _check_create(value):
    timeout = value['timeout_seconds']
    in_range = type(timeout) is int and 1 <= timeout <= 300
    if not _text_in(value['repeat_policy'], ('feasibility', 'pilot')) or not in_range:
        raise ValueError('invalid_experiment_request')


def _check_freeze(value):
    if not _ordinal(value['ordinal']) or value['kind'] not in ('tuning', 'final'):
        raise ValueError('invalid_experiment_comparison')


def _check_select(value):
    choice, ordinal = value['choice'], value['ordinal']
    keeps_base = choice == 'keep_base' and ordinal is None
    picks_candidate = choice == 'candidate' and _ordinal(ordinal)
    if not (keeps_base or picks_candidate):
        raise ValueError('invalid_experiment_selection')


def _check_arbitration(value):
    IC._digest(value['expected_binding_hash'])
    IC._text(value['reason'], 4000)
    if not _text_in(value['verdict'], ('pass', 'fail', 'unknown')):
        raise ValueError('invalid_semantic_owner_verdict')


_EXTRA_CHECKS = {
    'create': _check_create,
    'freeze': _check_freeze,
    'select': _check_select,
    'semantic-arbitrate': _check_arbitration,
}


def _allowed_fields(value, operation):
    allowed = _FIELDS[operation] | {'event_key'}
    if operation != 'create' or type(value) is not dict or 'candidate_policy' not in value:
        return allowed
    if not _text_in(value['candidate_policy'], (_ONLY_CANDIDATE_POLICY,)):
        raise ValueError('invalid_experiment_candidate_policy')
    return allowed | {'candidate_policy'}


def validate(value, operation):
    try:
        _json_tree(value)
        IC._fields(value, _allowed_fields(value, operation))
        event_key = value['event_key']
        if type(event_key) is not str or not 8 <= len(event_key) <= 160:
            raise ValueError('invalid_event_key')
        for field in _IDENTIFIER_FIELDS:
            if field in value:
                _identifier(value[field])
        for field in _GENERATION_FIELDS:
            if field in value:
                _generation(value[field])
        extra = _EXTRA_CHECKS.get(operation)
        if extra is not None:
            extra(value)
        return IC._frozen(value)
    except (KeyError, TypeError, ValueError, RecursionError):
        raise TrialRequestError() from None
