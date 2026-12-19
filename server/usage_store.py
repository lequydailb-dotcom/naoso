"""Token and cost ledger measured by Naota itself, across every provider.

Every reply Naota handles (Claude Code CLI, Codex, OpenRouter, OpenAI, Anthropic) carries its input and
output token counts, so this ledger is uniform no matter whether a provider exposes its quota. It is not
the account quota of a subscription plan, which most providers do not offer through an API.

Stored in STATE_DIR/usage.json:
    {"days":  {"YYYY-MM-DD": {"<provider>|<model>": {in, out, turns, cost}}},
     "total": {"<provider>|<model>": {in, out, turns, cost}}}
- one bucket per day (the last 30 days are kept) plus a running lifetime total;
- cost is the provider's own figure when it sends one (Claude Code CLI total_cost_usd). Otherwise a
  per-token API provider (usage_parsers.PER_TOKEN_PROVIDERS) is priced from usage_pricing.json, and a
  model missing from that table is logged with cost null in usage-events.jsonl (unknown, not free).
  Plan-based engines stay at 0.
"""

from __future__ import annotations

import localefmt  # configured time zone instead of a hard-coded UTC+7
import hashlib
import json
import math
import os
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

import quota_scheduler  # shared TPM ledger; it does not import this module back
import usage_parsers  # price table helpers (pure: no config, no DB)
from config import STATE_DIR

_PATH = STATE_DIR / 'usage.json'
# Append-only event log read by the token dashboard.
_EVENTS_PATH = STATE_DIR / 'usage-events.jsonl'
_LOCK = threading.Lock()
_KEEP_DAYS = 30
_TELEMETRY_ERRORS = {}

# Replay snapshots for TEAM observations live in this process only, not in usage.json (2026-11-13).
# A snapshot is what lets one observation arrive twice (some providers report a request's tokens more
# than once) and still be counted once. They used to be written to usage.json and kept for 30 days, and
# every record() re-read the file, filtered all snapshots and rewrote it. A busy Team adds a snapshot
# per model call (per tool round on API engines), so the file kept growing and every model call of any
# chat, team or background job stalled the event loop longer: 100 ms per call at 50,000 snapshots,
# 520 ms at 200,000. Open pages dropped their connection whenever a Team was working (a customer report).
# A team observation is keyed by the `execution_id` of its run, a random id created when the member's
# turn begins (main._team_engine_for). It can only recur inside that run of this process: a restart
# ends the run and a retry gets a new id. Holding these in memory, evicting the oldest first, therefore
# loses nothing. Other executions (improvement work, whose ids survive restarts) stay in the file.
_TEAM_SNAPSHOTS_MAX = 20_000
_TEAM_SNAPSHOTS: 'OrderedDict[tuple, dict]' = OrderedDict()
# Prefixes of the snapshot keys that belong in usage.json; a bare hash is a team leftover from before.
_EXECUTION_PREFIX = 'execution:'
_IMPROVEMENT_PREFIX = 'improvement:'
_FILE_SNAPSHOT_PREFIXES = (_IMPROVEMENT_PREFIX, _EXECUTION_PREFIX)
_CLI_EXPERIMENT_PROVIDERS = frozenset({'anthropic-cli', 'cli', 'claude'})


def _empty_counts() -> dict:
    return {'in': 0, 'out': 0, 'turns': 0, 'cost': 0.0}


# Telemetry gaps, counted per run so reports can say how complete their numbers are


def _error_key(execution):
    """Counter key for a run's metadata, or None when the run is not one we track."""
    import turn_context

    meta = execution or (turn_context.current() or {}).get('execution') or {}
    if 'operation_id' in meta:
        meta = turn_context.execution_metadata(meta)
        if meta is None:
            return None
        return (
            'improvement_operation',
            meta['experiment_id'],
            meta['operation_id'],
            meta['execution_id'],
        )
    if meta.get('team_id'):
        return (
            meta['team_id'],
            meta.get('task_id'),
            meta.get('execution_id') or meta.get('turn_id'),
        )
    if meta.get('experiment_id') and meta.get('trial_id'):
        return ('improvement', meta['experiment_id'], meta['trial_id'], meta.get('execution_id'))
    return None


def note_telemetry_error(execution=None) -> None:
    """Count a lost usage event in memory, so coverage stays honest even when the log is unwritable."""
    try:
        key = _error_key(execution)
        if key is None:
            return
        with _LOCK:
            _TELEMETRY_ERRORS[key] = _TELEMETRY_ERRORS.get(key, 0) + 1
    except Exception:
        pass


def telemetry_errors(team_id, task_id=None, execution_id=None) -> int:
    with _LOCK:
        return sum(
            count
            for key, count in _TELEMETRY_ERRORS.items()
            if len(key) == 3
            and key[0] == team_id
            and (task_id is None or key[1] == task_id)
            and (execution_id is None or key[2] == execution_id)
        )


def improvement_telemetry_errors(experiment_id, trial_id=None, execution_id=None) -> int:
    with _LOCK:
        return sum(
            count
            for key, count in _TELEMETRY_ERRORS.items()
            if len(key) == 4
            and key[0] == 'improvement'
            and key[1] == experiment_id
            and (trial_id is None or key[2] == trial_id)
            and (execution_id is None or key[3] == execution_id)
        )


def operation_telemetry_errors(experiment_id, operation_id, execution_id=None) -> int:
    with _LOCK:
        return sum(
            count
            for key, count in _TELEMETRY_ERRORS.items()
            if len(key) == 4
            and key[0] == 'improvement_operation'
            and key[1] == experiment_id
            and key[2] == operation_id
            and (execution_id is None or key[3] == execution_id)
        )


def _today() -> str:
    return localefmt.now().strftime('%Y-%m-%d')


def _days_ago(count: int) -> str:
    return (localefmt.now() - timedelta(days=count)).strftime('%Y-%m-%d')


# Prices

_PRICE_CACHE = {'mtime': None, 'prices': {}}


def _prices() -> dict:
    """The price table, reloaded only when usage_pricing.json changes (record() runs every turn)."""
    try:
        stamp = os.path.getmtime(usage_parsers._PRICING_PATH)
    except OSError:
        stamp = None
    stale = _PRICE_CACHE['mtime'] != stamp or not _PRICE_CACHE['prices']
    if stale:
        _PRICE_CACHE['prices'] = usage_parsers.load_prices()
        _PRICE_CACHE['mtime'] = stamp
    return _PRICE_CACHE['prices']


def _cost_for(provider: str, model: str, tin: int, tout: int, cost: float):
    """Cost of one turn.

    The provider's figure wins when there is one. A per-token API provider is priced from the table
    (None when the model is not listed); anything else is a plan turn at 0.0. Before this, every API
    turn was saved at 0.0 because no engine reports a bill, which made DeepSeek background work look
    free in both usage-events.jsonl and usage.json.
    """
    if cost > 0:
        return cost
    if str(provider or '').lower() not in usage_parsers.PER_TOKEN_PROVIDERS:
        return 0.0
    try:
        return usage_parsers.cost_or_none(model, tin, tout, _prices())
    except Exception:
        return None


# Files


def _append_event(provider: str, model: str, tin: int, tout: int, cost, **metadata) -> None:
    """Add one line to usage-events.jsonl for the token dashboard's indexer.

    Best effort: a failure is counted, never raised into the chat. API engines (OpenRouter, OpenAI,
    Anthropic) have no raw logs, so this is their only source; Claude and Codex are indexed from their
    own logs and the indexer skips their lines here to avoid counting twice.
    """
    try:
        moment = datetime.now(timezone.utc)
        entry = {
            'ts': int(moment.timestamp()),
            'day': _today(),
            'provider': provider or '?',
            'model': model or '?',
            'in': int(tin or 0),
            'out': int(tout or 0),
            # null means a per-token API model that usage_pricing.json does not list
            'cost': None if cost is None else round(float(cost), 8),
            **metadata,
        }
        line = json.dumps(entry, ensure_ascii=False)
        with open(_EVENTS_PATH, 'a', encoding='utf-8') as log:
            log.write(line + '\n')
    except Exception:
        note_telemetry_error(metadata.get('execution'))


def _drop_team_leftovers(d: dict) -> int:
    """Strip team snapshots that versions before 2026-11-13 stored in usage.json; return the count.

    Their runs died with the process that wrote them, so none can be replayed (see _TEAM_SNAPSHOTS).
    The next save writes the file without them.
    """
    snapshots = d.get('event_snapshots')
    if not isinstance(snapshots, dict) or not snapshots:
        return 0
    kept = {
        key: value
        for key, value in snapshots.items()
        if isinstance(key, str) and key.startswith(_FILE_SNAPSHOT_PREFIXES)
    }
    removed = len(snapshots) - len(kept)
    if removed:
        d['event_snapshots'] = kept
    return removed


def _read_ledger():
    """Parsed usage.json, or None when it is missing or unreadable."""
    try:
        if not _PATH.exists():
            return None
        return json.loads(_PATH.read_text(encoding='utf-8'))
    except Exception:
        return None


def _load() -> dict:
    stored = _read_ledger()
    if not isinstance(stored, dict):
        return {'days': {}, 'total': {}}
    try:
        stored.setdefault('days', {})
        stored.setdefault('total', {})
        _drop_team_leftovers(stored)
    except Exception:
        return {'days': {}, 'total': {}}
    return stored


def compact() -> int:
    """Rewrite usage.json without team snapshots left by an older version; return how many went.

    The server calls this once at startup on a worker thread, so a file that grew to many megabytes is
    small again before the first chat turn reads it. Otherwise the first record() does the same work.
    """
    with _LOCK:
        stored = _read_ledger()
        if not isinstance(stored, dict):
            return 0
        removed = _drop_team_leftovers(stored)
        if removed:
            stored.setdefault('days', {})
            stored.setdefault('total', {})
            _save(stored)
        return removed


def _save(d: dict) -> None:
    try:
        staging = _PATH.with_suffix('.json.tmp')
        staging.write_text(json.dumps(d, ensure_ascii=False), encoding='utf-8')
        staging.replace(_PATH)
    except Exception:
        pass


def _trim_days(ledger: dict) -> None:
    for old_day in sorted(ledger['days'])[:-_KEEP_DAYS]:
        ledger['days'].pop(old_day, None)


def _keep_recent_snapshots(snapshots: dict) -> dict:
    """Improvement snapshots are kept forever; the rest only while their day is retained."""
    cutoff = _days_ago(_KEEP_DAYS)
    return {
        key: value
        for key, value in snapshots.items()
        if key.startswith(_IMPROVEMENT_PREFIX) or value['day'] >= cutoff
    }


# Improvement runs on Claude Code: rebuilt from request observations


def _observation_slot(event: dict) -> str:
    if event['event_kind'] == 'cli_fallback':
        return 'summary'
    if event.get('request_id'):
        return 'request:' + event['request_id']
    return usage_parsers.observation_key(event)


def _projection_totals(result: dict, events: list) -> dict:
    money = result['money']
    spent = sum(
        money.get(field) or 0
        for field in ('reported_usd', 'estimated_usd', 'subscription_equivalent_usd')
    )
    if result['requests'] is not None:
        turns = result['requests']
    else:
        turns = int(any(item.get('tokens_known') for item in events))
    return {
        'in': result['tokens_in'] or 0,
        'out': result['tokens_out'] or 0,
        'cost': spent,
        'turns': turns,
    }


def _project_improvement(provider, model, metadata):
    """Recompute the legacy and TPM projections of one attempt from its observations.

    Works for interrupted CLI runs too: each new observation replaces the earlier snapshot.
    """
    from usage_execution import _aggregate, _attempt_key, quota_points

    identity = json.dumps([provider, model, *_attempt_key(metadata)], separators=(',', ':'))
    attempt_key = _IMPROVEMENT_PREFIX + hashlib.sha256(identity.encode()).hexdigest()
    event = {'provider': provider, 'model': model, 'ts': time.time(), 'day': _today(), **metadata}
    slot = _observation_slot(event)
    with _LOCK:
        ledger = _load()
        stored_snapshots = ledger.setdefault('event_snapshots', {})
        before = stored_snapshots.get(attempt_key) or {}
        observations = before.get('observations') or {}
        earlier = observations.get(slot)
        if earlier:
            event['ts'], event['day'] = earlier['ts'], earlier['day']
        observations[slot] = event
        seen_events = list(observations.values())
        totals_now = _projection_totals(_aggregate(seen_events), seen_events)
        day = before.get('day') or event['day']
        row_key = provider + '|' + model
        for bucket in (ledger['days'].setdefault(day, {}), ledger['total']):
            row = bucket.setdefault(row_key, {'in': 0, 'out': 0, 'cost': 0.0, 'turns': 0})
            for name, value in totals_now.items():
                row[name] += value - before.get(name, 0)
        stored_snapshots[attempt_key] = {'day': day, **totals_now, 'observations': observations}
        # Lifetime totals outlast the daily window, so the improvement replay evidence must too:
        # otherwise a late provider correction would count as a new bill and a new TPM sample.
        ledger['event_snapshots'] = _keep_recent_snapshots(stored_snapshots)
        _trim_days(ledger)
        _save(ledger)
        quota_scheduler.observe_snapshot(provider, model, attempt_key, quota_points(seen_events))


# Recording a turn


def _clean_reported(cost):
    if cost is None:
        return None
    figure = float(cost)
    if not math.isfinite(figure) or figure < 0:
        return None
    return figure


def _estimate(model, tin, tout, cache_read, cache_create):
    prices = _prices()
    guess = usage_parsers.cost_or_none(model, tin, tout, prices)
    if guess is None or not (cache_read or cache_create):
        return guess
    fresh_input = max(0, tin - int(cache_read or 0) - int(cache_create or 0))
    return usage_parsers.estimate_cost(
        {
            'model': model,
            'input': fresh_input,
            'output': tout,
            'cache_read': cache_read or 0,
            'cache_create': cache_create or 0,
        },
        prices,
    )


def _billing_mode(provider, requested):
    if requested:
        return requested
    if provider in usage_parsers.PER_TOKEN_PROVIDERS:
        return 'api'
    if provider == 'ollama-local':
        return 'local'
    return 'subscription'


def _money(mode, reported, estimate, price_version) -> dict:
    if mode == 'local':
        amount, provenance = 0.0, 'local'
    elif mode == 'api':
        amount = estimate if reported is None else reported
        if reported is not None:
            provenance = 'provider_reported'
        elif amount is not None:
            provenance = 'estimated'
        else:
            provenance = 'unknown'
    else:
        amount = estimate if reported is None else reported
        provenance = 'subscription' if amount is None else 'subscription_equivalent'
    priced_by_table = provenance == 'estimated' or (
        provenance == 'subscription_equivalent' and reported is None
    )
    version = None
    if priced_by_table:
        version = price_version or ('usage_pricing.json:' + str(_PRICE_CACHE['mtime']))
    return {
        'currency': 'USD',
        'amount': amount,
        'provenance': provenance,
        'billing_mode': mode,
        'price_version': version,
    }


def _record_one(ledger: dict, row_key: str, day: str, ex, metadata, provider, tin, tout, cost):
    """Apply one turn to the ledger and return the (input, output) token deltas it added."""
    added_in, added_out, added_cost, added_turns = tin, tout, cost, 1
    if ex:
        # Replaceable projection stored_snapshots, not a second source of bills: replaying the same
        # observation keeps the legacy Telegram totals unchanged, like the index does.
        observation = usage_parsers.observation_key({'provider': provider, **metadata})
        team_run = bool(ex.get('team_id'))
        if team_run:
            replay_key = (str(_PATH), observation)
            previous = _TEAM_SNAPSHOTS.get(replay_key) or {}
        else:
            stored_snapshots = ledger.setdefault('event_snapshots', {})
            replay_key = _EXECUTION_PREFIX + observation
            previous = stored_snapshots.get(replay_key) or {}
        if previous:
            day = previous['day']
            added_in -= previous['in']
            added_out -= previous['out']
            added_cost -= previous['cost']
            added_turns = 0
        fresh = {'day': day, 'in': tin, 'out': tout, 'cost': cost}
        if team_run:
            _TEAM_SNAPSHOTS[replay_key] = fresh
            _TEAM_SNAPSHOTS.move_to_end(replay_key)
            while len(_TEAM_SNAPSHOTS) > _TEAM_SNAPSHOTS_MAX:
                _TEAM_SNAPSHOTS.popitem(last=False)
        else:
            stored_snapshots[replay_key] = fresh
            ledger['event_snapshots'] = _keep_recent_snapshots(stored_snapshots)
    for bucket in (ledger['days'].setdefault(day, {}), ledger['total']):
        row = bucket.setdefault(row_key, _empty_counts())
        row['in'] += added_in
        row['out'] += added_out
        row['turns'] += added_turns
        row['cost'] += added_cost
    return added_in, added_out


def _log_event(ex, provider, model, tin, tout, cost, metadata) -> None:
    try:
        _append_event(provider, model, tin, tout, cost, **metadata)
    except Exception:
        note_telemetry_error(ex)


def record(
    provider: str,
    model: str,
    tin=0,
    tout=0,
    cost=None,
    *,
    execution=None,
    event_id=None,
    request_id=None,
    source_id=None,
    event_kind='request',
    status=None,
    billing_mode=None,
    price_version=None,
    cache_read=0,
    cache_create=0,
    expected_requests=None,
    telemetry_errors=0,
    usage_complete=None,
) -> None:
    """Add one turn to today's bucket and the lifetime total; a turn with nothing to count is skipped."""
    import turn_context

    run = turn_context.execution_metadata(
        execution or (turn_context.current() or {}).get('execution')
    )
    counted = event_kind != 'execution'
    input_known = counted and tin is not None
    output_known = counted and tout is not None
    both_known = input_known and output_known
    reported = _clean_reported(cost)
    tin = max(0, int(tin or 0))
    tout = max(0, int(tout or 0))
    if not run and tin <= 0 and tout <= 0 and float(reported or 0.0) <= 0:
        return
    event_cost = _cost_for(provider, model, tin, tout, float(reported or 0.0))
    cost = float(event_cost or 0.0)
    meta = {}
    if run:
        estimate = _estimate(model, tin, tout, cache_read, cache_create) if both_known else None
        mode = _billing_mode(provider, billing_mode)
        meta = {
            'schema': 1,
            'event_id': str(event_id or request_id or uuid.uuid4().hex),
            'request_id': str(request_id) if request_id else None,
            'source_id': str(source_id or provider),
            'event_kind': event_kind,
            'status': status,
            'execution': run,
            'tokens_known': both_known,
            'in': tin if input_known else None,
            'out': tout if output_known else None,
            'cache_read': cache_read,
            'cache_create': cache_create,
            'expected_requests': expected_requests,
            'telemetry_errors': int(telemetry_errors or 0),
            'usage_complete': usage_complete if type(usage_complete) is bool else None,
            'money': _money(mode, reported, estimate, price_version),
        }
    if run and run.get('experiment_id') and provider in _CLI_EXPERIMENT_PROVIDERS:
        _log_event(run, provider, model, tin, tout, event_cost, meta)
        try:
            _project_improvement(provider, model, meta)
        except Exception:
            note_telemetry_error(run)
        return
    if run and (not both_known or event_kind == 'cli_detail'):
        _log_event(run, provider, model, tin, tout, event_cost, meta)
        return
    row_key = f"{provider or '?'}|{model or '?'}"
    with _LOCK:
        ledger = _load()
        added_in, added_out = _record_one(
            ledger, row_key, _today(), run, meta, provider, tin, tout, cost
        )
        _trim_days(ledger)
        _save(ledger)
    _log_event(run, provider, model, tin, tout, event_cost, meta)
    # The shared TPM ledger. record() is the one place every model call passes through (chat, loops,
    # background tasks, reminders, Telegram, CLI, Codex), whereas admit_quota only sees the four
    # canary paths. Without this hook the ACCOUNT quota would burn unseen and the canary would think
    # more tokens remain than really do.
    quota_scheduler.observe(provider, model, max(0, added_in + added_out))


# Reports


def _rollup(bucket: dict) -> dict:
    """Turn `<provider>|<model>` keys into a list of rows plus a grand total."""
    totals = _empty_counts()
    rows = []
    ranked = sorted(bucket.items(), key=lambda pair: -(pair[1]['in'] + pair[1]['out']))
    for key, counts in ranked:
        provider, _, model = key.partition('|')
        rows.append({'provider': provider, 'model': model, **counts})
        for field in totals:
            totals[field] += counts.get(field, 0)
    return {'items': rows, 'total': totals}


def daily(n: int = 14) -> list:
    """The last `n` days, oldest first, with empty days filled in so a chart axis stays continuous.

    Each entry is {day, in, out, cost, turns}.
    """
    by_day = _load().get('days', {})
    today = datetime.now(localefmt.tz()).date()
    series = []
    for back in range(n - 1, -1, -1):
        label = (today - timedelta(days=back)).strftime('%Y-%m-%d')
        sums = {'in': 0, 'out': 0, 'cost': 0.0, 'turns': 0}
        for counts in by_day.get(label, {}).values():
            sums['in'] += counts.get('in', 0)
            sums['out'] += counts.get('out', 0)
            sums['cost'] += counts.get('cost', 0.0)
            sums['turns'] += counts.get('turns', 0)
        series.append({'day': label, **sums})
    return series


# Provider names Claude Code CLI records under; it costs real money only when signed in with an API key.
CLAUDE_CLI_PROVIDERS = frozenset({'cli', 'anthropic-cli', 'claude'})


def billed_day(day: str, claude_on_api_key: bool = False) -> dict:
    """Money really charged on `day`, for screens that show spending (the Office page).

    For plan engines usage.json also stores their own price figure (Claude Code's total_cost_usd,
    Grok's) as `cost`, meaning what the turn WOULD cost on the API, not a charge. Only per-token API
    providers count here, plus Claude Code on an API key; all other turns are plan turns at $0 that
    still count in `turns`. Returns {cost, turns, plan_turns}.
    """
    charged, turns, plan_turns = 0.0, 0, 0
    for key, counts in _load().get('days', {}).get(day, {}).items():
        provider = key.partition('|')[0].lower()
        turn_count = int(counts.get('turns', 0) or 0)
        turns += turn_count
        paid = provider in usage_parsers.PER_TOKEN_PROVIDERS or (
            claude_on_api_key and provider in CLAUDE_CLI_PROVIDERS
        )
        if paid:
            charged += float(counts.get('cost', 0.0) or 0.0)
        else:
            plan_turns += turn_count
    return {'cost': round(charged, 4), 'turns': turns, 'plan_turns': plan_turns}


def summary() -> dict:
    ledger = _load()
    day = _today()
    return {
        'day': day,
        'today': _rollup(ledger['days'].get(day, {})),
        'all_time': _rollup(ledger.get('total', {})),
    }
