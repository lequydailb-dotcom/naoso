"""Choosing which recorded requests count for an execution, with no side effects. Used by the
execution usage views and by the usage index cache."""

from __future__ import annotations

from collections import defaultdict

# Money provenance -> the field of the money summary it adds to.
_MONEY_FIELD = {
    'provider_reported': 'reported_usd',
    'estimated': 'estimated_usd',
    'subscription_equivalent': 'subscription_equivalent_usd',
}
_REQUEST_KINDS = ('request', 'cli_detail')
_TOKEN_FIELDS = ('in', 'out')


def _attempt_key(event):
    run = event.get('execution') or {}
    owner = run.get('experiment_id') or run.get('team_id')
    which = run.get('execution_id') or run.get('turn_id') or event.get('event_id')
    return owner, which, run.get('attempt')


def _money(events):
    summary = {'currency': 'USD'}
    summary.update(dict.fromkeys(_MONEY_FIELD.values()))
    summary.update(
        dict.fromkeys(('unknown_requests', 'subscription_requests', 'local_requests'), 0)
    )
    for event in events:
        money = event.get('money') or {}
        billing = money.get('billing_mode')
        if billing == 'subscription':
            summary['subscription_requests'] += 1
        if billing == 'local':
            summary['local_requests'] += 1
        field = _MONEY_FIELD.get(money.get('provenance'))
        amount = money.get('amount')
        if field and amount is not None and money.get('currency') == 'USD':
            summary[field] = round((summary[field] or 0) + amount, 8)
        elif money.get('provenance') != 'local':
            summary['unknown_requests'] += 1
    return summary


def _session_of(event):
    return (event.get('execution') or {}).get('cli_session_id')


def _index_sessions(events, details):
    """Group events by attempt and build the per-session tables, each in a single pass."""
    by_attempt = defaultdict(list)
    attempts_in_session = defaultdict(set)
    for event in events:
        key = _attempt_key(event)
        by_attempt[key].append(event)
        session = _session_of(event)
        if session:
            attempts_in_session[session].add(key)
    details_in_session = defaultdict(list)
    shared_sessions = set()
    for detail in details:
        session = detail.get('session_id')
        if session:
            details_in_session[session].append(detail)
            if detail.get('ambiguous_session'):
                shared_sessions.add(session)
    return by_attempt, attempts_in_session, details_in_session, shared_sessions


def _as_request(detail, run, anchor):
    """A CLI detail line turned into a request observation of this attempt."""
    cached = detail['cache_read'] + detail['cache_create']
    return {
        **detail,
        'event_kind': 'cli_detail',
        'execution': run,
        'provider': anchor.get('provider'),
        'raw_observation': True,
        'in': detail['input'] + cached,
        'out': detail['output'],
        'tokens_known': True,
    }


def _dedupe(requests, session):
    """Collapse requests that share a provider request id; anonymous ones come first."""
    by_identity = {}
    unnamed = []
    for request in requests:
        request_id = request.get('request_id')
        if not request_id:
            unnamed.append(request)
            continue
        identity = (request.get('provider'), _session_of(request) or session, request_id)
        earlier = by_identity.get(identity)
        # Two reported copies of one request keep the first time stamp.
        both_reported = earlier and not (
            request.get('raw_observation') or earlier.get('raw_observation')
        )
        if both_reported:
            request = {**request, 'ts': earlier.get('ts'), 'day': earlier.get('day')}
        by_identity[identity] = request
    return unnamed + list(by_identity.values())


def _attempts(events, details=()):
    """Pick each attempt's requests by provider identity; never by equal token counts or by day.

    Events and details are each read once (2026-11-13). Before that every attempt rescanned all
    events and all details to find its CLI session, so the cost grew with the square of a team's
    history: 59 s for a 3,000-turn team on an API engine at every GET /teams/{id}, while the page
    gave up at 30 s and asked again until the server answered no one (customer report: pages drop
    their connection on a busy Team). The tables built up front give the same answers."""
    by_attempt, attempts_in_session, details_in_session, shared_sessions = _index_sessions(
        events, list(details)
    )
    for key, group in by_attempt.items():
        fallback = [event for event in group if event.get('event_kind') == 'cli_fallback']
        requests = [event for event in group if event.get('event_kind') in _REQUEST_KINDS]
        anchor = (fallback or requests or group)[-1]
        run = anchor.get('execution') or {}
        session = run.get('cli_session_id')
        shared = bool(session) and (
            len(attempts_in_session.get(session, ())) > 1 or session in shared_sessions
        )
        linked = bool(session) and run.get('cli_session_new') and not shared
        raw = list(details_in_session.get(session, ())) if linked else []
        requests.extend(_as_request(detail, run, anchor) for detail in raw)
        yield {
            'key': key,
            'group': group,
            'fallback': fallback,
            'requests': _dedupe(requests, session),
            'raw': raw,
            'ambiguous_session': shared,
        }


def _token_total(rows, field):
    return sum(row.get(field) or 0 for row in rows)


def _partial_summary(latest, requests):
    """A summary without its own token counts, filled from the larger of the two readings."""
    filled = dict(latest)
    for field in _TOKEN_FIELDS:
        readings = [row[field] for row in requests if row.get(field) is not None]
        options = [sum(readings)] if readings else []
        if latest.get(field) is not None:
            options.append(latest[field])
        filled[field] = max(options) if options else None
    return filled


def _known_tokens(observed, field):
    present = [row[field] for row in observed if row.get(field) is not None]
    return sum(present) if present else None


class _Tally:
    """Counters gathered while walking the attempts."""

    def __init__(self):
        self.observed = []
        self.money_events = []
        self.unresolved = 0
        self.missing = 0
        self.missing_requests = 0
        self.persisted_errors = 0
        self.request_count = 0
        self.requests_complete = True
        self.statuses = defaultdict(int)

    def take(self, rows, *, count=True, money=True):
        self.observed.extend(rows)
        if money:
            self.money_events.extend(rows)
        if count:
            self.request_count += len(rows)

    def summary(self, latest, requests):
        """Use the CLI summary `latest`, replacing its tokens with the details only when they add up."""
        known = [row for row in requests if row.get('tokens_known')]
        matches = (
            bool(known)
            and len(known) == len(requests)
            and latest.get('tokens_known')
            and all(_token_total(known, field) == latest.get(field) for field in _TOKEN_FIELDS)
        )
        # The provider summary owns its API-equivalent amount: details replace the tokens and
        # the request count, never the money a second time.
        self.money_events.append(latest)
        if matches:
            self.take(known, money=False)
            return
        self.observed.append(
            latest if latest.get('tokens_known') else _partial_summary(latest, requests)
        )
        self.requests_complete = False
        self.unresolved += len(requests)
        if not latest.get('tokens_known'):
            self.missing += 1

    def attempt(self, attempt):
        missing_before = self.missing
        group = attempt['group']
        lifecycle = [event for event in group if event.get('event_kind') == 'execution']
        fallback = attempt['fallback']
        requests = attempt['requests']
        if attempt['ambiguous_session']:
            self.requests_complete = False
            self.unresolved += 1
        expected = max((event.get('expected_requests') or 0 for event in lifecycle), default=0)
        reported = max((event.get('telemetry_errors') or 0 for event in group), default=0)
        self.persisted_errors += reported
        if expected > len(requests):
            self.missing_requests += expected - len(requests)
            self.requests_complete = False
        for event in lifecycle + fallback:
            self.statuses[event.get('status') or 'unknown'] += 1
        if fallback:
            self.summary(fallback[-1], requests)
        elif requests:
            self.take(requests)
        else:
            self.missing += 1
            self.requests_complete = False
        if any(event.get('usage_complete') is False for event in lifecycle):
            # An attempt that says its usage is incomplete is missing at most once.
            if self.missing == missing_before:
                self.missing += 1
            self.requests_complete = False


def _aggregate(events, details=(), telemetry_errors=0):
    attempts = list(_attempts(events, details))
    tally = _Tally()
    for attempt in attempts:
        tally.attempt(attempt)
    observed = tally.observed
    errors = max(telemetry_errors, tally.persisted_errors)
    every_token_known = all(row.get('tokens_known') for row in observed)
    tokens_complete = (
        every_token_known
        and tally.missing == 0
        and tally.missing_requests == 0
        and tally.unresolved == 0
        and not errors
    )
    requests_complete = tally.requests_complete and not errors
    money = _money(tally.money_events)
    unpriced = money['unknown_requests']
    any_events = bool(events)
    if not any_events:
        status = 'unknown'
    elif tokens_complete and requests_complete and not errors and not unpriced:
        status = 'observed'
    else:
        status = 'partial'
    money_complete = (
        any_events
        and not tally.missing
        and not tally.missing_requests
        and unpriced == 0
        and not errors
    )
    coverage = {
        'status': status,
        'observed_requests': tally.request_count,
        'unobserved_attempts': tally.missing,
        'unresolved_events': tally.unresolved,
        'missing_requests': tally.missing_requests,
        'telemetry_errors': errors,
        'tokens_complete': any_events and tokens_complete,
        'money_complete': money_complete,
        'requests_complete': any_events and requests_complete,
        'scope': 'instrumented_executions',
        'cli_detail': 'linked_and_reconciled_only',
    }
    return {
        'attempts': len(attempts),
        'requests': tally.request_count if requests_complete and events else None,
        'tokens_in': _known_tokens(observed, 'in'),
        'tokens_out': _known_tokens(observed, 'out'),
        'money': money,
        'coverage': coverage,
        'statuses': dict(tally.statuses),
        'cost_behavior': 'observe_only',
    }


def quota_points(events):
    """Each request keeps its own observation time; a summary only adds what the requests left
    unexplained."""
    points = []
    for attempt in _attempts(events):
        requests = attempt['requests']
        timed = [
            (event['ts'], sum(event.get(field) or 0 for field in _TOKEN_FIELDS))
            for event in requests
        ]
        if not attempt['fallback']:
            points.extend(timed)
            continue
        summary = attempt['fallback'][-1]
        leftover = [
            summary.get(field) - _token_total(requests, field)
            if summary.get(field) is not None
            else 0
            for field in _TOKEN_FIELDS
        ]
        if summary.get('tokens_known') and any(value < 0 for value in leftover):
            # The readings disagree, so no later request boundary can be trusted.
            earliest = min([summary['ts']] + [at for at, _ in timed])
            points.append((earliest, summary['in'] + summary['out']))
            continue
        points.extend((min(at, summary['ts']), amount) for at, amount in timed)
        points.append((summary['ts'], sum(max(0, value) for value in leftover)))
    return points
