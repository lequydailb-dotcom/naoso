"""Team usage, read only, built on the usage event and index pipeline that already exists.

A Team turn or an agent call only points at an execution; it is never a second bill. A CLI total
stays partial until request detail that is linked on purpose makes its token counts add up."""

import sqlite3
from collections import Counter, defaultdict
from contextlib import closing

import usage_execution
import usage_index
import usage_store

_TEAM_DB = 'team.sqlite3'
_RESONANCE_DB = 'resonance.sqlite3'
_MIRROR_PREFIX = 'team_turn:'
_PARTIAL = {
    'status': 'partial',
    'tokens_complete': False,
    'money_complete': False,
    'requests_complete': False,
}


def _open_read_only(path):
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)


def _team_turn_refs(conn, team_id, task_id, refs) -> None:
    sql = 'SELECT turn_id,role FROM team_turns WHERE team_id=? AND engine_at IS NOT NULL'
    params = [team_id] if task_id is None else [team_id, task_id]
    if len(params) > 1:
        sql += ' AND task_id=?'
    for turn_id, role in conn.execute(sql, params):
        refs[turn_id] = {'role': role, 'shared': False}


def _agent_call_refs(conn, team_id, refs) -> None:
    rows = conn.execute(
        'SELECT id,purpose,reason_ref,mirror_ref,attempt FROM agent_calls '
        'WHERE context_ref=? AND engine_at IS NOT NULL',
        ('team:' + team_id,),
    )
    for call_id, purpose, reason_ref, mirror_ref, attempt in rows:
        mirrored = str(mirror_ref).startswith(_MIRROR_PREFIX)
        key = mirror_ref.split(':', 1)[1] if mirrored else reason_ref
        # A mirror is the very execution team_turns already holds. A reason reused after an
        # error keeps its attempts apart until someone links them explicitly.
        if not mirror_ref and key in refs:
            key = 'call:' + str(call_id)
        entry = {'role': purpose, 'shared': not mirror_ref, 'attempt': attempt}
        refs.setdefault(key, entry)


def _known_executions(team_id, task_id):
    """Evidence of executions that sent no telemetry; tokens and costs are never read here."""
    refs: dict = {}
    sources: list = []
    failures = 0
    folder = usage_store._PATH.parent
    present = [name for name in (_TEAM_DB, _RESONANCE_DB) if (folder / name).is_file()]
    for db_name in present:
        try:
            with closing(_open_read_only(folder / db_name)) as conn:
                if db_name == _TEAM_DB:
                    _team_turn_refs(conn, team_id, task_id, refs)
                elif task_id is None:
                    _agent_call_refs(conn, team_id, refs)
            sources.append(db_name)
        except (sqlite3.Error, OSError):
            failures += 1
    return refs, sources, failures


def _execution_of(event) -> dict:
    return event.get('execution', {})


def _mark_partial(view) -> None:
    view['coverage'].update(_PARTIAL)
    view['requests'] = None


def _count_unobserved(result, events, team_id, task_id):
    refs, sources, failures = _known_executions(team_id, task_id)
    seen_turns = {_execution_of(event).get('turn_id') for event in events}
    unseen = [ref for key, ref in refs.items() if key not in seen_turns]
    by_role = Counter(ref['role'] or 'unknown' for ref in unseen)
    coverage = result['coverage']
    coverage['execution_sources'] = sources
    coverage['execution_reference_errors'] = failures
    coverage['unobserved_by_role'] = dict(by_role)
    coverage['unscoped_background'] = 'cross_context_review_not_allocated'
    coverage['unobserved_attempts'] += len(unseen)
    result['attempts'] += len(unseen)
    if unseen or failures:
        _mark_partial(result)
    shared = result.get('shared') if task_id is None else None
    if shared is None:
        return
    shared_unseen = sum(1 for ref in unseen if ref['shared'])
    shared['attempts'] += shared_unseen
    shared['coverage']['unobserved_attempts'] += shared_unseen
    if shared_unseen:
        _mark_partial(shared)


def _summarise(team_id, task_id):
    rows, request_detail = usage_index.execution_events(team_id, task_id)
    aggregate = usage_execution._aggregate
    summary = aggregate(rows, request_detail, usage_store.telemetry_errors(team_id, task_id))
    grouped = defaultdict(list)
    for row in rows:
        grouped[_execution_of(row).get('role') or 'unresolved'].append(row)
    summary['roles'] = {role: aggregate(grouped[role], request_detail) for role in sorted(grouped)}
    if task_id is None:
        untasked = [row for row in rows if not _execution_of(row).get('task_id')]
        summary['shared'] = aggregate(untasked, request_detail)
    _count_unobserved(summary, rows, team_id, task_id)
    summary['team_id'], summary['task_id'] = team_id, task_id
    return summary


def _empty_view(team_id, task_id):
    """What a view looks like when reading usage failed: zero totals, one telemetry error."""
    aggregate = usage_execution._aggregate
    blank = aggregate([], telemetry_errors=1)
    blank.update({'team_id': team_id, 'task_id': task_id, 'roles': {}})
    if task_id is None:
        blank['shared'] = aggregate([])
    return blank


def _usage_view(team_id, task_id):
    try:
        return _summarise(team_id, task_id)
    except Exception:  # a usage page must never take the Team page down with it
        return _empty_view(team_id, task_id)


def task_usage(team_id, task_id) -> dict:
    """Usage of one task inside a Team."""
    return _usage_view(team_id, task_id)


def team_usage(team_id) -> dict:
    """Usage of a whole Team, with the share no task claims under `shared`."""
    return _usage_view(team_id, None)
