"""A team's usage block stays cheap no matter how much the team has worked (customer report
2026-11-13: pages lose their connection after heavy Team use).

    python tests/python/test_team_usage_scale.py

1. `usage_execution._attempts` picks the same attempts as the version before it, on random
   histories (shared CLI sessions, ambiguous sessions, request details, repeated request ids),
   but stops rescanning every event for every attempt: that cost 59 s for a single open of a
   team with 3,000 turns.
2. `team_api._team_usage_cached`: calls arriving while a team is being added up do not redo the
   same work, and figures that were slow to add up are kept for longer.

Self-contained: NAOTA_STATE_DIR points at a temp dir. No network, no model.
"""

from _paths import SERVER  # noqa: E402,F401
import os
import random
import tempfile
import threading
import time
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

SCRATCH = Path(tempfile.mkdtemp(prefix='naota-team-usage-scale-'))
os.environ['NAOTA_STATE_DIR'] = str(SCRATCH / 'state')
os.environ['NAOTA_NO_REAL_TEAM_ENGINE'] = '1'
(SCRATCH / 'state').mkdir(parents=True, exist_ok=True)

import team_api  # noqa: E402
import team_usage  # noqa: E402
import usage_execution as ue  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {str(extra)[:300]}' if extra and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


# ------------------------------------------------------------------
# The reference: `_attempts` as it stood before 2026-11-13
# ------------------------------------------------------------------
def _session_is_ambiguous(events, details, session_id):
    if not session_id:
        return False
    keys_on_session = {
        ue._attempt_key(e)
        for e in events
        if e.get('execution', {}).get('cli_session_id') == session_id
    }
    if len(keys_on_session) > 1:
        return True
    return any(d.get('session_id') == session_id and d.get('ambiguous_session') for d in details)


def _detail_as_request(detail, execution, provider):
    return {
        **detail,
        'event_kind': 'cli_detail',
        'execution': execution,
        'provider': provider,
        'raw_observation': True,
        'in': detail['input'] + detail['cache_read'] + detail['cache_create'],
        'out': detail['output'],
        'tokens_known': True,
    }


def _dedupe_requests(requests, session_id):
    """Requests sharing an id collapse to the last one; a corrected request keeps the first time."""
    by_identity = {}
    without_id = []
    for request in requests:
        if not request.get('request_id'):
            without_id.append(request)
            continue
        execution_session = (request.get('execution') or {}).get('cli_session_id') or session_id
        identity = (request.get('provider'), execution_session, request['request_id'])
        earlier = by_identity.get(identity)
        if earlier and not request.get('raw_observation') and not earlier.get('raw_observation'):
            request = {**request, 'ts': earlier.get('ts'), 'day': earlier.get('day')}
        by_identity[identity] = request
    return without_id + list(by_identity.values())


def reference_attempts(events, details=()):
    """The old quadratic selection, kept as the yardstick for the new one."""
    grouped = defaultdict(list)
    for event in events:
        grouped[ue._attempt_key(event)].append(event)
    for key, group in grouped.items():
        fallback = [e for e in group if e.get('event_kind') == 'cli_fallback']
        requests = [e for e in group if e.get('event_kind') in ('request', 'cli_detail')]
        anchor = (fallback or requests or group)[-1]
        execution = anchor.get('execution') or {}
        session_id = execution.get('cli_session_id')
        ambiguous = _session_is_ambiguous(events, details, session_id)
        own_details = []
        if session_id and execution.get('cli_session_new') and not ambiguous:
            own_details = [d for d in details if d.get('session_id') == session_id]
        for detail in own_details:
            requests.append(_detail_as_request(detail, execution, anchor.get('provider')))
        yield {
            'key': key,
            'group': group,
            'fallback': fallback,
            'requests': _dedupe_requests(requests, session_id),
            'raw': own_details,
            'ambiguous_session': ambiguous,
        }


# ------------------------------------------------------------------
# Random team histories
# ------------------------------------------------------------------
def _api_turn(rng, index, execution, events):
    """Several requests without a CLI session; ids repeat sometimes (a corrected request)."""
    for k in range(rng.randint(1, 6)):
        request_id = f'rq_{index}_{rng.randint(0, 3)}' if rng.random() < 0.8 else None
        events.append(
            {
                'provider': 'deepseek',
                'event_kind': 'request',
                'event_id': f'ev_{index}_{k}',
                'request_id': request_id,
                'execution': dict(execution),
                'tokens_known': True,
                'in': 100 + k,
                'out': 10,
                'ts': 1000 + index * 10 + k,
                'day': '2026-11-13',
            }
        )
    if rng.random() < 0.7:
        events.append(
            {
                'provider': 'deepseek',
                'event_kind': 'execution',
                'event_id': f'x_{index}',
                'execution': dict(execution),
                'tokens_known': False,
                'expected_requests': rng.randint(0, 6),
                'status': 'completed',
                'ts': 1000 + index * 10 + 9,
            }
        )


def _cli_turn(rng, index, execution, events, details):
    """One summary on a session that is its own, shared with the previous turn, or ambiguous."""
    shares_previous = rng.random() < 0.15 and index > 0
    session_id = f'sess_{index - 1}' if shares_previous else f'sess_{index}'
    execution.update(cli_session_id=session_id, cli_session_new=rng.random() < 0.8)
    events.append(
        {
            'provider': 'anthropic-cli',
            'event_kind': 'cli_fallback',
            'event_id': f's_{index}',
            'execution': execution,
            'tokens_known': rng.random() < 0.9,
            'in': 900,
            'out': 90,
            'status': 'completed',
            'ts': 1000 + index * 10,
        }
    )
    if rng.random() < 0.6:
        for k in range(rng.randint(1, 4)):
            details.append(
                {
                    'session_id': session_id,
                    'request_id': f'cli_{index}_{k}',
                    'input': 300,
                    'output': 30,
                    'cache_read': 5,
                    'cache_create': 1,
                    'ts': 1000 + index * 10 + k,
                }
            )
    if rng.random() < 0.05:
        details.append({'session_id': session_id, 'ambiguous_session': True})


def random_history(rng, turns):
    events = []
    details = []
    for index in range(turns):
        execution = {
            'team_id': 'tm_1',
            'task_id': f't_{index % 7}',
            'turn_id': f'tu_{index}',
            'execution_id': f'ex_{index}',
            'attempt': 1,
            'role': rng.choice(['work', 'plan', 'leader_reply']),
        }
        if rng.random() < 0.5:
            _api_turn(rng, index, execution, events)
        else:
            _cli_turn(rng, index, execution, events, details)
    rng.shuffle(details)
    return events, details


# ------------------------------------------------------------------
# 1. Same selection as before
# ------------------------------------------------------------------
matching = 0
histories = 0
for seed in range(60):
    rng = random.Random(seed)
    events, details = random_history(rng, rng.randint(1, 60))
    histories += 1
    if list(ue._attempts(events, details)) == list(reference_attempts(events, details)):
        matching += 1
    # The aggregate must also be stable from one call to the next.
    if ue._aggregate(events, details) != ue._aggregate(events, details):
        matching -= 1
check(
    'the attempt selection is the same as before on 60 random team histories',
    matching == histories,
    (matching, histories),
)
check('no events: no attempts', list(ue._attempts([], [])) == [] and list(ue._attempts([])) == [])
check(
    'an event whose execution is null does not break the selection',
    len(list(ue._attempts([{'event_kind': 'request', 'event_id': 'a', 'execution': None}]))) == 1,
)

one_detail = {
    'session_id': 'sess_0',
    'request_id': 'r',
    'input': 1,
    'output': 1,
    'cache_read': 0,
    'cache_create': 0,
}
one_pass_details = (d for d in [one_detail])
fresh_cli_summary = {
    'provider': 'anthropic-cli',
    'event_kind': 'cli_fallback',
    'event_id': 's',
    'execution': {
        'team_id': 'tm',
        'execution_id': 'e',
        'attempt': 1,
        'cli_session_id': 'sess_0',
        'cli_session_new': True,
    },
}
check(
    'details given as a one-pass iterator are still all read',
    len(list(ue._attempts([fresh_cli_summary], one_pass_details))[0]['raw']) == 1,
)

# ------------------------------------------------------------------
# 2. The work no longer grows with the square of the history
# ------------------------------------------------------------------
events, details = random_history(random.Random(7), 1500)
key_lookups = {'n': 0}
real_attempt_key = ue._attempt_key


def counted_attempt_key(event):
    key_lookups['n'] += 1
    return real_attempt_key(event)


with patch.object(ue, '_attempt_key', counted_attempt_key):
    attempt_count = len(list(ue._attempts(events, details)))
check(
    'one identity lookup per event, not one per event per attempt',
    key_lookups['n'] <= 2 * len(events),
    (key_lookups['n'], len(events), attempt_count),
)

# ------------------------------------------------------------------
# 3. One call adds a team up at a time; the others reuse its figures
# ------------------------------------------------------------------
computed_for = []
release = threading.Event()


def slow_team_usage(team_id):
    computed_for.append(team_id)
    release.wait(5)
    return {'team_id': team_id, 'n': len(computed_for)}


def run_threads(threads):
    for thread in threads:
        thread.start()


team_api._usage_cache.clear()
team_api._usage_flights.clear()
answers = []
with patch.object(team_usage, 'team_usage', slow_team_usage):
    openers = [
        threading.Thread(target=lambda: answers.append(team_api._team_usage_cached('tm_a')))
        for _ in range(8)
    ]
    run_threads(openers)
    time.sleep(0.3)
    started_while_waiting = len(computed_for)
    release.set()
    for thread in openers:
        thread.join(10)
check(
    '8 opens of the same team at once start ONE computation',
    started_while_waiting == 1 and len(computed_for) == 1,
    computed_for,
)
check(
    'and all 8 get its figures',
    len(answers) == 8 and all(a == {'team_id': 'tm_a', 'n': 1} for a in answers),
    answers[:3],
)

# Figures past their time while a refresh is already running: the last ones come back at once.
with team_api._usage_lock:
    stored_at, cached_value, ttl = team_api._usage_cache['tm_a']
    team_api._usage_cache['tm_a'] = (stored_at - ttl - 1, cached_value, ttl)
release.clear()
computed_for.clear()
with patch.object(team_usage, 'team_usage', slow_team_usage):
    refresher = threading.Thread(target=lambda: team_api._team_usage_cached('tm_a'))
    refresher.start()
    time.sleep(0.2)
    began = time.monotonic()
    served_meanwhile = team_api._team_usage_cached('tm_a')
    waited = time.monotonic() - began
    release.set()
    refresher.join(10)
check(
    'a refresh in flight: another call gets the last figures without waiting',
    waited < 0.15 and served_meanwhile == cached_value,
    (round(waited, 3), served_meanwhile),
)
check('and does not start a second refresh', computed_for == ['tm_a'], computed_for)
with patch.object(team_usage, 'team_usage', slow_team_usage):
    after_refresh = team_api._team_usage_cached('tm_a')
check(
    'after the refresh the new figures are served from the cache',
    after_refresh['n'] == 1 and computed_for == ['tm_a'],
    after_refresh,
)

# A computation that raises must not leave the team marked as busy.
team_api._usage_cache.clear()


def failing_team_usage(team_id):
    raise RuntimeError('boom')


try:
    with patch.object(team_usage, 'team_usage', failing_team_usage):
        team_api._team_usage_cached('tm_b')
    raised = False
except RuntimeError:
    raised = True
check(
    'an error while adding up leaves no call marked as running',
    raised and 'tm_b' not in team_api._usage_flights,
    dict(team_api._usage_flights),
)

# ------------------------------------------------------------------
# 4. Figures that were slow to add up are kept longer
# ------------------------------------------------------------------
check(
    'a quick team is refreshed every 15 s as before',
    team_api._usage_ttl(0.02) == team_api._USAGE_TTL_S == 15.0,
)
check(
    'a team that takes 2 s to add up is refreshed every 40 s',
    team_api._usage_ttl(2.0) == 40.0,
    team_api._usage_ttl(2.0),
)
check(
    'never kept longer than 10 minutes',
    team_api._usage_ttl(3600.0) == team_api._USAGE_TTL_MAX_S == 600.0,
)

print()
if failures:
    print(f'{len(failures)} FAILED: {failures}')
    raise SystemExit(1)
print('ALL OK')
