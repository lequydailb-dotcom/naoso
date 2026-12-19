"""What the owner sees of stored trial evidence, read cold: the usage index is never refreshed.

Usage is shown as the snapshot saved with the result; when there is none it stays unknown, and a
GET neither ingests events nor rebuilds telemetry. Private checker reasons and evidence, answers,
artifacts, baseline text and native paths are never part of this view.
"""

from __future__ import annotations

import json
import math
from contextlib import closing

import improvement_store as IM
from evidence_store import redact
from improvement_blobs import AssetUnavailable
from improvement_trial_records import _brain
from improvement_trials import TrialStore

_VERDICTS = {'pass', 'fail', 'unknown'}
_MONEY = ('reported_usd', 'estimated_usd', 'subscription_equivalent_usd')
_COUNTERS = ('attempts', 'requests', 'tokens_in', 'tokens_out')
_COMPLETENESS = ('tokens_complete', 'money_complete', 'requests_complete')
_COVERAGE_STATES = ('observed', 'partial', 'unknown')
_POINTER_KEYS = {'result_id', 'result_hash', 'blob_hash'}
_MAX_CHECKS = 1000

_LINK_QUERIES = {
    4: 'SELECT * FROM improvement_view_trial_links '
    'WHERE comparison_id=? AND brain_id=? AND cell_position=?',
    3: 'SELECT * FROM improvement_preparation_trial_links '
    'WHERE preparation_id=? AND brain_id=? AND cell_position=?',
    2: 'SELECT * FROM improvement_experiment_trial_links '
    'WHERE comparison_id=? AND brain_id=? AND cell_position=?',
}


def _unavailable():
    return AssetUnavailable('trial_view_unavailable')


def _verdict(value):
    if type(value) is str and value in _VERDICTS:
        return value
    raise _unavailable()


def _count(value):
    if type(value) is int and value >= 0:
        return value
    return None


def _amount(value):
    if type(value) not in (int, float):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def _dict_or_empty(value):
    return value if type(value) is dict else {}


def _usage(value=None):
    snapshot = _dict_or_empty(value)
    coverage = _dict_or_empty(snapshot.get('coverage'))
    money = _dict_or_empty(snapshot.get('money'))
    state = coverage.get('status')
    view = {'origin': 'stored_result' if snapshot else 'unavailable'}
    for name in _COUNTERS:
        view[name] = _count(snapshot.get(name))
    spend = {'currency': 'USD'}
    for name in _MONEY:
        spend[name] = _amount(money.get(name))
    view['money'] = spend
    covered = {'status': state if state in _COVERAGE_STATES else 'unknown'}
    for name in _COMPLETENESS:
        covered[name] = coverage.get(name) is True
    view['coverage'] = covered
    return view


def _checks(rows):
    if type(rows) is not list or len(rows) > _MAX_CHECKS:
        raise _unavailable()
    cleaned = []
    for entry in rows:
        if type(entry) is not dict:
            raise _unavailable()
        name = entry.get('id')
        if type(name) is not str or not 1 <= len(name) <= 128:
            raise _unavailable()
        cleaned.append({'id': name, 'verdict': _verdict(entry.get('verdict'))})
    return cleaned


def _validated(version, request):
    # Imported lazily, like the protocol modules expect.
    if version == 4:
        from improvement_view_trial_protocol import validate_request_v4

        return validate_request_v4(request)
    if version == 3:
        from improvement_preparation_protocol import validate_preparation_request_v3

        return validate_preparation_request_v3(request)
    from improvement_experiment_protocol import validate_request_v2

    return validate_request_v2(request)


def _view_link_matches(link, checked) -> bool:
    if link['experiment_id'] != checked['pins']['experiment_id']:
        return False
    if any(link[name] != wanted for name, wanted in checked['view'].items()):
        return False
    if any(link[name] != checked[name] for name in ('case_id', 'repeat', 'variant')):
        return False
    return link['pair_id'] == checked['lineage']['pair_id']


def _check_lineage(connection, brain, row, request):
    """Versions 2 to 4 point at a link row that must name this very trial and request."""
    version = request.get('version')
    if version not in _LINK_QUERIES:
        return
    checked = _validated(version, request)
    place = checked['preparation'] if version == 3 else checked['lineage']
    first_key = place['preparation_id'] if version == 3 else place['comparison_id']
    query = _LINK_QUERIES[version]
    link = connection.execute(query, (first_key, brain, place['cell_position'])).fetchone()
    if link is None or link['trial_id'] != row['id']:
        raise _unavailable()
    if link['request_hash'] != row['request_hash']:
        raise _unavailable()
    if version == 4 and not _view_link_matches(link, checked):
        raise _unavailable()


def _result_pointer(connection, brain, identifier, row):
    stored = connection.execute(
        'SELECT result_json FROM improvement_trial_attempts '
        'WHERE trial_id=? AND brain_id=? AND attempt=?',
        (identifier, brain, row['attempt']),
    ).fetchone()
    if stored is None:
        raise _unavailable()
    if not stored['result_json']:
        return None
    pointer = json.loads(stored['result_json'])
    if pointer is None:
        return None
    if type(pointer) is not dict or set(pointer) != _POINTER_KEYS:
        raise _unavailable()
    sealed = connection.execute(
        'SELECT result_hash,blob_hash FROM improvement_trial_results '
        'WHERE id=? AND trial_id=? AND brain_id=? AND attempt=?',
        (pointer['result_id'], identifier, brain, row['attempt']),
    ).fetchone()
    if sealed is None:
        raise PermissionError('trial_result_unavailable')
    if (
        sealed['result_hash'] != pointer['result_hash']
        or sealed['blob_hash'] != pointer['blob_hash']
    ):
        raise _unavailable()
    return pointer


def _base_view(current, request):
    view = {}
    for name in ('trial_id', 'status', 'generation', 'attempt', 'attempts'):
        view[name] = current[name]
    for name in ('case_set_id', 'case_id', 'variant', 'repeat'):
        view[name] = request[name]
    engine = request['engine_config']
    view['experiment_id'] = request['pins']['experiment_id']
    view['selection'] = {
        name: engine[name] for name in ('provider', 'engine_id', 'model', 'reasoning')
    }
    view['verdict'] = None
    view['evaluation'] = None
    view['execution_checks'] = []
    view['usage'] = _usage()
    version = request.get('version')
    if version in (2, 4):
        view['experiment_lineage'] = request['lineage']
    if version == 4:
        view['effective_view'] = request['view']
    if version == 3:
        view['preparation_lineage'] = request['preparation']
    return view


def _evaluation_view(evaluation):
    summary = {}
    for name in ('verdict', 'mandatory_verdict', 'business_verdict'):
        summary[name] = _verdict(evaluation[name])
    summary['criteria'] = _checks(evaluation['criteria'])
    return summary


def read_trial(assets, principal, identifier):
    brain = _brain(principal)
    if type(assets) is not IM.ImprovementStore:
        raise TypeError('concrete_trial_view_required')
    if IM._schema_version(assets.store) < 3:
        raise PermissionError('trial_record_unavailable')
    trials = TrialStore(assets)  # the constructor only keeps paths and dependencies
    with closing(assets.store._conn()) as connection:
        connection.execute('BEGIN')
        row = trials._row(connection, brain, identifier)
        current = trials._public(connection, row)
        request = current['request']
        if IM._hash(request) != row['request_hash']:
            raise _unavailable()
        _check_lineage(connection, brain, row, request)
        pointer = _result_pointer(connection, brain, identifier, row)
    view = _base_view(current, request)
    if pointer is not None:
        report = trials.read_result(
            principal, identifier, current['attempt'], result_id=pointer['result_id']
        )
        if IM._hash(report) != pointer['result_hash']:
            raise _unavailable()
        evaluation = report['evaluation']
        view['verdict'] = _verdict(report['verdict'])
        view['artifact_hash'] = report['artifact_hash']
        view['contract_hash'] = report['contract_hash']
        view['evaluation'] = _evaluation_view(evaluation)
        view['execution_checks'] = _checks(report['mandatory'])
        view['usage'] = _usage(report.get('usage'))
    if redact(view) != view:
        raise _unavailable()
    return view
