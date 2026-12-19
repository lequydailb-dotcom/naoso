"""Who owns a qualification, answered with SQL alone over the existing claim registry.

Ownership holds even when cases are stopped, renamed or moved to another split. It creates no
new claim or exposure: the CaseStore tables stay the single registry of those."""

_HAS_EXPERIMENTS = (
    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='improvement_experiments'"
)

# An experiment owns the case set when it names it directly (by id, case set id or hash), or
# when a fingerprint of the incoming set matches one in the experiment's qualification split.
_OWNER_QUERY = ' '.join(
    (
        'SELECT 1 FROM improvement_experiments x',
        'WHERE x.brain_id=? AND (',
        'x.id=?',
        "OR json_extract(x.definition_json,'$.case_set_id')=?",
        "OR json_extract(x.definition_json,'$.case_set_hash')=?",
        'OR EXISTS(',
        'SELECT 1 FROM improvement_case_families arriving',
        'JOIN improvement_case_families held',
        'ON held.brain_id=arriving.brain_id AND held.fingerprint=arriving.fingerprint',
        'WHERE arriving.brain_id=x.brain_id AND arriving.case_set_id=?',
        "AND held.case_set_id=json_extract(x.definition_json,'$.case_set_id')",
        "AND held.split='qualification'))",
        'LIMIT 1',
    )
)

# A tuning case whose fingerprint also sits in a holdout split of any case set.
_TUNING_IN_HOLDOUT = ' '.join(
    (
        'SELECT 1 FROM improvement_case_families tune',
        'JOIN improvement_case_families hold',
        'ON hold.brain_id=tune.brain_id AND hold.fingerprint=tune.fingerprint',
        "WHERE tune.brain_id=? AND tune.case_set_id=? AND tune.split='tuning'",
        "AND hold.split IN ('qualification','regression')",
        'LIMIT 1',
    )
)

# A tuning case whose fingerprint has already been claimed for qualification.
_TUNING_CLAIMED = ' '.join(
    (
        'SELECT 1 FROM improvement_case_families tune',
        'JOIN improvement_qualification_claims claim',
        'ON claim.brain_id=tune.brain_id AND claim.fingerprint=tune.fingerprint',
        "WHERE tune.brain_id=? AND tune.case_set_id=? AND tune.split='tuning'",
        'LIMIT 1',
    )
)


def _any_row(connection, query: str, params: tuple = ()) -> bool:
    return connection.execute(query, params).fetchone() is not None


def experiment_owned(connection, brain, case_set_id, pins):
    """Exact ownership including aliases, decided without decrypting any private input."""
    if not _any_row(connection, _HAS_EXPERIMENTS):
        return False
    params = (
        brain,
        pins.get('experiment_id'),
        case_set_id,
        pins.get('case_set_hash'),
        case_set_id,
    )
    return _any_row(connection, _OWNER_QUERY, params)


def require_legacy_qualification(connection, brain, case_set_id, pins):
    """Refuse when the nine bare pins are asked to prove final arm or runtime readiness.

    Final B execution waits for C's semantic evidence and D's qualified effective view. No
    caller flag and no canonical bundle lookup can replace those, not even for the baseline
    counterpart."""
    if experiment_owned(connection, brain, case_set_id, pins):
        raise PermissionError('experiment_qualification_lineage_required')


def require_tuning_families(connection, brain, case_set_id):
    """Guard shared by the improver and views: a consumed holdout alias never turns into tuning."""
    params = (brain, case_set_id)
    for query in (_TUNING_IN_HOLDOUT, _TUNING_CLAIMED):
        if _any_row(connection, query, params):
            raise PermissionError('improver_holdout_alias')
