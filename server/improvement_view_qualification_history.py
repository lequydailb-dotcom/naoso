"""Final-qualification history for prompt views, rebuilt from SQL rows and stored blobs.

Nothing here reads the current source tree or asks native profile authority: callers get the
picture that was published at the time, and any drift raises instead of being smoothed over.
"""

import json

import improvement_cases as IC
import improvement_store as IM
from improvement_experiment_protocol import definition
from improvement_view_history import _json_blob

OPERATION = 'view_final_qualification_reserve'

# Experiment definition fields that become qualification pins unchanged.
_DEFINITION_PINS = (
    'experiment_id',
    'base_bundle_hash',
    'contract_hash',
    'case_set_hash',
    'engine_config_hash',
    'grant_hash',
    'scope_hash',
    'policy_version',
)
# Link columns the reservation event has to replay to, in this order.
_REPLAYED_LINK_COLUMNS = (
    'comparison_id',
    'reservation_id',
    'binding_hash',
    'selection_hash',
    'pins_hash',
    'family_hash',
)
# The exact key set of a published comparison report event.
_PUBLICATION_KEYS = frozenset(
    {'report_id', 'report_hash', 'comparison_id', 'generation', 'complete'}
)
_REPORT_HASH_COLUMNS = ('ordinal', 'id', 'report_hash', 'policy_hash')


def _first(connection, table, brain, **columns):
    """First row of `table` in this brain whose named columns equal the given values."""
    where = ''.join(f' AND {name}=?' for name in columns)
    query = f'SELECT * FROM {table} WHERE brain_id=?{where}'
    return connection.execute(query, (brain, *columns.values())).fetchone()


def _final_comparison(connection, brain, comparison_id):
    row = _first(connection, 'improvement_comparisons', brain, id=comparison_id)
    if row is None:
        raise PermissionError('view_final_comparison_unavailable')
    if row['kind'] != 'final':
        raise PermissionError('view_final_comparison_required')
    return row


def _candidate_was_chosen(comparison, experiment, value, selection, arm):
    """True when the stored selection picked this comparison's arm under the same definition."""
    if selection is None or arm is None:
        return False
    return (
        selection['choice'] == 'candidate'
        and selection['ordinal'] == comparison['ordinal']
        and selection['definition_hash'] == experiment['definition_hash']
        and IM._hash(value) == experiment['definition_hash']
        and comparison['definition_hash'] == experiment['definition_hash']
        and comparison['arm_hash'] == arm['envelope_hash']
    )


def _selection_event(connection, brain, experiment, selection):
    """The experiment_select chosen behind `selection`, its result and its generation."""
    chosen = connection.execute(
        'SELECT * FROM improvement_events '
        "WHERE operation='experiment_select' AND brain_id=? AND event_key=?",
        (brain, selection['event_key']),
    ).fetchone()
    if chosen is None:
        raise PermissionError('view_final_selection_event_unavailable')
    result = json.loads(chosen['result_json'])
    generation = result.get('generation')
    consistent = (
        type(generation) is int
        and generation >= 2
        and result.get('experiment_id') == experiment['id']
        and result.get('definition_hash') == experiment['definition_hash']
        and result.get('phase') == 'comparing'
    )
    if not consistent or chosen['request_hash'] != IM._hash(
        {
            'experiment_id': experiment['id'],
            'choice': 'candidate',
            'ordinal': selection['ordinal'],
            'expected_generation': generation - 1,
        }
    ):
        raise IM.ConflictError('view_final_selection_event_changed')
    return chosen, result, generation


def _evidence_refs(connection, brain, experiment, selection):
    """Pair each declared arm ordinal with the [report_id, report_hash] the selection cites."""
    ordinals = [
        row[0]
        for row in connection.execute(
            'SELECT ordinal FROM improvement_experiment_arms '
            'WHERE brain_id=? AND experiment_id=? ORDER BY ordinal LIMIT 3',
            (brain, experiment['id']),
        )
    ]
    cited = json.loads(selection['evidence_json'])
    well_formed = (
        1 <= len(ordinals) <= 2
        and type(cited) is list
        and len(cited) == len(ordinals)
        and all(type(pair) is list and len(pair) == 2 for pair in cited)
    )
    if not well_formed:
        raise IM.ConflictError('view_final_selection_reports_changed')
    return zip(ordinals, cited)


def _check_publication(connection, brain, report, before_event_id, generation):
    """The report must have been published, complete, before the selection event."""
    announced = connection.execute(
        "SELECT * FROM improvement_events WHERE operation='comparison_report' AND brain_id=? "
        "AND json_extract(result_json,'$.report_id')=? "
        "AND json_extract(result_json,'$.report_hash')=? "
        "AND json_extract(result_json,'$.comparison_id')=? "
        'AND id<? ORDER BY id DESC LIMIT 1',
        (brain, report['id'], report['report_hash'], report['comparison_id'], before_event_id),
    ).fetchone()
    if announced is None:
        raise PermissionError('view_final_report_publication_unavailable')
    announcement = json.loads(announced['result_json'])
    published_at = announcement.get('generation')
    if (
        set(announcement) == _PUBLICATION_KEYS
        and type(published_at) is int
        and 2 <= published_at < generation
        and announcement['complete'] is True
        and announced['request_hash']
        == IM._hash(
            {'comparison_id': report['comparison_id'], 'expected_generation': published_at - 1}
        )
    ):
        return
    raise IM.ConflictError('view_final_report_publication_changed')


def _tuning_report(connection, brain, experiment, event, generation, ordinal, ref):
    report_id, report_hash = ref
    IC._text(report_id, 128)
    IC._digest(report_hash)
    report = connection.execute(
        'SELECT cr.*,c.ordinal,c.kind,c.arm_hash,c.definition_hash '
        'FROM improvement_comparison_reports cr JOIN improvement_comparisons c '
        'ON c.id=cr.comparison_id AND c.brain_id=cr.brain_id '
        'WHERE cr.brain_id=? AND cr.id=? AND cr.experiment_id=?',
        (brain, report_id, experiment['id']),
    ).fetchone()
    if (
        report is None
        or report['report_hash'] != report_hash
        or report['blob_hash'] != report_hash
        or report['ordinal'] != ordinal
        or report['kind'] != 'tuning'
        or report['definition_hash'] != experiment['definition_hash']
    ):
        raise IM.ConflictError('view_final_selection_reports_changed')
    _check_publication(connection, brain, report, event['id'], generation)
    return dict(report)


def selection_rows(connection, brain, comparison_id):
    """Everything a final comparison rests on, re-checked row by row, plus a hash of it."""
    comparison = _final_comparison(connection, brain, comparison_id)
    experiment = _first(
        connection, 'improvement_experiments', brain, id=comparison['experiment_id']
    )
    spec = definition(json.loads(experiment['definition_json']))
    selection = _first(
        connection, 'improvement_experiment_selections', brain, experiment_id=experiment['id']
    )
    arm = _first(
        connection,
        'improvement_experiment_arms',
        brain,
        experiment_id=experiment['id'],
        ordinal=comparison['ordinal'],
    )
    if not _candidate_was_chosen(comparison, experiment, spec, selection, arm):
        raise PermissionError('view_final_selection_unavailable')
    event, result, generation = _selection_event(connection, brain, experiment, selection)
    tuning = [
        _tuning_report(connection, brain, experiment, event, generation, ordinal, ref)
        for ordinal, ref in _evidence_refs(connection, brain, experiment, selection)
    ]
    fingerprint = IM._hash(
        {
            'version': 1,
            'brain_id': brain,
            'comparison_id': comparison_id,
            'definition_hash': experiment['definition_hash'],
            'candidate_id': arm['candidate_id'],
            'selection_event_key': selection['event_key'],
            'selection_request_hash': event['request_hash'],
            'selection_result_hash': IM._hash(result),
            'reports': [[report[name] for name in _REPORT_HASH_COLUMNS] for report in tuning],
        }
    )
    return {
        'experiment': dict(experiment),
        'definition': spec,
        'comparison': dict(comparison),
        'arm': dict(arm),
        'selection': dict(selection),
        'reports': tuning,
        'selection_hash': fingerprint,
    }


def pins_for(frame):
    """Qualification pins implied by a selection frame."""
    source = frame['definition']
    pins = {field: source[field] for field in _DEFINITION_PINS}
    pins['candidate_bundle_hash'] = frame['arm']['envelope_hash']
    return pins


def families(connection, brain, case_set_id):
    """Sorted distinct fingerprints of the qualification families in a case set."""
    found = {
        row[0]
        for row in connection.execute(
            "SELECT fingerprint FROM improvement_case_families WHERE split='qualification' "
            'AND brain_id=? AND case_set_id=?',
            (brain, case_set_id),
        )
    }
    if not found:
        raise ValueError('qualification_cases_required')
    return sorted(found)


def _link_agrees(link, claim, request, pins):
    return (
        link['experiment_id'] == request['pins']['experiment_id']
        and link['case_set_id'] == request['case_set_id']
        and link['candidate_id'] == request['lineage']['candidate_id']
        and link['binding_hash'] == request['view']['binding_hash']
        and claim['case_set_id'] == link['case_set_id']
        and pins == request['pins']
        and claim['pins_hash'] == IM._hash(pins)
        and link['pins_hash'] == claim['pins_hash']
        and claim['status'] in ('reserved', 'consumed')
        and (claim['status'] == 'reserved') == (claim['consumed_at'] is None)
    )


def _split_conflicts(case, request, claim):
    """Qualification cases must name this claim; regression cases must not name any."""
    split = case['split']
    if split == 'qualification':
        return request.get('qualification_id') != claim['id']
    if split == 'regression':
        return 'qualification_id' in request
    return True


def qualification_metadata(connection, brain, request):
    """The view qualification stored_link and claim a request points at, checked against it."""
    has_links = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='improvement_view_qualification_links'"
    ).fetchone()
    if has_links is None:
        raise PermissionError('view_qualification_unavailable')
    stored_link = _first(
        connection,
        'improvement_view_qualification_links',
        brain,
        comparison_id=request['lineage']['comparison_id'],
    )
    if stored_link is None:
        raise PermissionError('view_qualification_unavailable')
    claim = IC.CaseStore._row(
        connection, 'improvement_qualification', brain, stored_link['reservation_id']
    )
    pins = json.loads(claim['pins_json'])
    IC.CaseStore._pin_shape(pins)
    case_row = IC.CaseStore._case(
        None, connection, brain, request['case_set_id'], request['case_id']
    )
    if not _link_agrees(stored_link, claim, request, pins) or _split_conflicts(
        case_row, request, claim
    ):
        raise IM.ConflictError('view_qualification_request_changed')
    return dict(stored_link), dict(claim)


def _report_blob_agrees(blobs, brain, frame, row):
    stored = _json_blob(blobs, brain, row['blob_hash'])
    if (
        stored.get('comparison_id') != row['comparison_id']
        or stored.get('arm_hash') != row['arm_hash']
        or IM._hash(stored['policy']) != row['policy_hash']
        or stored['summary'].get('complete') is not True
    ):
        return False
    if row['ordinal'] != frame['selection']['ordinal']:
        return True
    return stored['summary'].get('selection_supported') is True


def load_qualification(connection, brain, request, proof, *, blobs):
    """Rebuild a stored view qualification and confirm its reservation event still replays."""
    link, reservation = qualification_metadata(connection, brain, request)
    chosen = selection_rows(connection, brain, proof['comparison']['id'])
    expected_families = families(connection, brain, link['case_set_id'])
    claimed_families = sorted(
        row[0]
        for row in connection.execute(
            'SELECT fingerprint FROM improvement_qualification_claims '
            'WHERE brain_id=? AND reservation_id=?',
            (brain, reservation['id']),
        )
    )
    unchanged = (
        link['selection_hash'] == chosen['selection_hash']
        and link['selection_event_key'] == chosen['selection']['event_key']
        and request['pins'] == pins_for(chosen)
        and claimed_families == expected_families
        and link['family_hash'] == IM._hash(expected_families)
    )
    if not unchanged:
        raise IM.ConflictError('view_qualification_history_changed')
    for report_row in chosen['reports']:
        if not _report_blob_agrees(blobs, brain, chosen, report_row):
            raise IM.ConflictError('view_qualification_report_changed')
    recorded = {column: link[column] for column in _REPLAYED_LINK_COLUMNS}
    replayed = IM.ImprovementStore._replay(
        connection,
        brain,
        link['reservation_event_key'],
        OPERATION,
        {
            'comparison_id': link['comparison_id'],
            'binding_hash': link['binding_hash'],
            'selection_hash': link['selection_hash'],
        },
    )
    if replayed != recorded:
        raise PermissionError('view_qualification_event_unavailable')
    return {'link': link, 'claim': reservation, 'selection': chosen}
