"""Pure parsers and pricing for the token dashboard: no config, no database, only dicts and paths in.

Every parser returns a normalised UsageEvent (a dict), which keeps them testable on their own:

    ts            int, epoch seconds
    day           'YYYY-MM-DD' in the owner's configured time zone
    provider      'claude' | 'codex' | 'api'
    engine, model, project, session_id
    source        'naota' | 'manual'
    activity      'chat' | 'background' | 'subagent' | 'manual'
    input, output, cache_read, cache_create, turns   ints

Billable input is input + cache_read + cache_create.

`turns` counts the MODEL CALLS the event covers, not the questions the owner asked (one question with
tool use makes several calls). For Claude each assistant line is one call, so 1; a Codex rollout file
covers a whole session, so it is the number of token_count records. It is the denominator of "tokens
per turn", which is exactly what the context savings act on.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone

import localefmt

_PRICING_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'usage_pricing.json')

# Providers billing PER TOKEN to the owner's own API key, so every token is cash. usage_store.record()
# prices their turns when it writes them (engines report tokens, never a bill). Deliberately absent: the
# plan-based CLIs (Claude Code, Codex, Grok Build, Antigravity), Ollama Cloud (a monthly plan) and a
# local Ollama (free).
PER_TOKEN_PROVIDERS = frozenset(
    {
        'openrouter',
        'openai',
        'anthropic',
        'anthropic-api',
        'gemini',
        'groq',
        'deepseek',
        'openai-compat',
        'anthropic-compat',
    }
)

# OpenRouter marks its zero-price models with this suffix.
_FREE_SUFFIX = ':free'

# Price-table field -> UsageEvent field it multiplies, in the order the cost is summed.
_PRICED_FIELDS = (
    ('in', 'input'),
    ('out', 'output'),
    ('cache_read', 'cache_read'),
    ('cache_write', 'cache_create'),
)


def _local_zone():
    """The zone that cuts statistics into days, read from the settings on every call.

    A function rather than a constant, so a change on the Settings page applies at once without a
    restart. Changing the zone shifts the day boundary for NEW data only: a stored day string keeps
    the day it was given ("2026-08-14" written under UTC+7 stays that day after a move to UTC+9). That
    leaves one ripple in the series at the moment of the change, which is far better than rewriting
    history to smooth it.
    """
    return localefmt.tz()


def observation_key(event):
    """Stable identity of one observation; a retry in another host execution stays a separate one."""
    execution = event.get('execution') or {}
    identity = [
        event.get('provider'),
        event.get('source_id'),
        execution.get('execution_id') or execution.get('turn_id'),
        execution.get('attempt'),
        event.get('event_id'),
    ]
    encoded = json.dumps(identity, sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def load_prices(path: str = None) -> dict:
    """The `prices` table of usage_pricing.json: {model prefix: {in, out, cache_read, cache_write}}.

    A missing or broken file gives {}, which prices everything at 0 instead of blocking anything."""
    try:
        with open(path or _PRICING_PATH, encoding='utf-8') as handle:
            document = json.load(handle) or {}
        return document.get('prices', {}) or {}
    except Exception:
        return {}


# One-slot memo, model -> best price key, for the table it was built from. usage_index._group prices
# every row, and the linear scan of the table was 65% of summary() (measured on 1825 rows: 26,748
# calls, 160,491 startswith, for 11 distinct models and a 6-key table). The table itself is held, not
# its id(), so the id cannot be reused by another dict.
_price_key_memo = {'table': None, 'keys': {}}


def _khoa_gia(model: str, prices: dict) -> str:
    """The LONGEST price-table key that prefixes `model`, or '' when none does. Memoised.

    Two spellings are tried: the name as given ('claude-opus-5') and what follows the last '/'
    ('anthropic/claude-opus-4' -> 'claude-opus-4'). OpenRouter always names models '<vendor>/<model>',
    so matching the raw name alone would price every OpenRouter model at 0, on the one path where the
    owner pays real cash.
    """
    if _price_key_memo['table'] is not prices:
        _price_key_memo.update(table=prices, keys={})
    known = _price_key_memo['keys']
    if model in known:
        return known[model]
    known[model] = _longest_key(model, prices)
    return known[model]


def _longest_key(model, prices: dict) -> str:
    name = str(model or '')
    # A ':free' model costs nothing. Matched against the table, 'deepseek/deepseek-r1:free' would take
    # the 'deepseek-r1' price, an invented bill that would flow into "cash this month" and could make
    # the budget brake stop background work over money never spent.
    if _FREE_SUFFIX in name:
        return ''
    spellings = [model]
    if '/' in name:
        spellings.append(name.rsplit('/', 1)[-1])
    # Every spelling is scanned before choosing. Stopping at the first that matches would let
    # 'deepseek/deepseek-r1' settle for the vendor key 'deepseek' and never reach 'deepseek-r1', the
    # price of a cheaper model.
    chosen = ''
    for spelling in spellings:
        for key in prices:
            if len(key) > len(chosen) and spelling.startswith(key):
                chosen = key
    return chosen


def estimate_cost(ev: dict, prices: dict) -> float:
    """USD for one UsageEvent from the table (USD per million tokens); 0 when the model is not priced."""
    key = _khoa_gia(ev.get('model') or '', prices)
    if not key:
        return 0.0
    rates = prices[key]
    total = 0
    for rate_field, event_field in _PRICED_FIELDS:
        total = total + int(ev.get(event_field) or 0) * float(rates.get(rate_field) or 0)
    return total / 1_000_000.0


def cost_or_none(model: str, tin: int, tout: int, prices: dict):
    """USD for one API turn, or None when the table has no price for the model.

    None is deliberately not 0: an unknown price must not read as a free turn. An OpenRouter ':free'
    model really is free, so it gives 0.0."""
    if _FREE_SUFFIX in str(model or ''):
        return 0.0
    if _khoa_gia(model or '', prices):
        return estimate_cost({'model': model, 'input': tin, 'output': tout}, prices)
    return None


def _stamp(value):
    """ISO time (a trailing Z allowed) -> (epoch seconds, local day), or None when unreadable."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        day = moment.astimezone(_local_zone()).strftime('%Y-%m-%d')
        return int(moment.timestamp()), day
    except Exception:
        return None


def _last_segment(path: str) -> str:
    """Last component of a path written with either slash, '(unknown)' when there is none."""
    cleaned = str(path).replace('\\', '/').rstrip('/') if path else ''
    return cleaned.rsplit('/', 1)[-1] or '(unknown)'


def _claude_activity(record: dict, source: str, session_id: str, chat_sessions: set) -> str:
    if record.get('isSidechain'):
        return 'subagent'
    if source == 'manual':
        return 'manual'
    return 'chat' if session_id in chat_sessions else 'background'


def parse_claude_line(obj: dict, chat_sessions: set, session_brains: dict = None) -> dict | None:
    """One decoded JSONL line of Claude Code -> UsageEvent, or None.

    Skipped: anything but type=assistant, a missing or synthetic model, no usage, zero tokens.

    session_brains maps session id -> brain path (session_brain.py). Naota runs every engine with the
    project root as cwd, so a project taken from cwd lumps everything together ('naota' / 'app'); when
    the session's brain is known its name is the better label, otherwise cwd as before.
    """
    if not isinstance(obj, dict) or obj.get('type') != 'assistant':
        return None
    message = obj.get('message') or {}
    model = message.get('model')
    usage = message.get('usage')
    if not model or model == '<synthetic>' or not isinstance(usage, dict):
        return None
    fresh = int(usage.get('input_tokens') or 0)
    produced = int(usage.get('output_tokens') or 0)
    cache_hit = int(usage.get('cache_read_input_tokens') or 0)
    cache_write = int(usage.get('cache_creation_input_tokens') or 0)
    if fresh + produced + cache_hit + cache_write <= 0:
        return None

    entrypoint = obj.get('entrypoint') or ''
    source = 'naota' if entrypoint.startswith('sdk') else 'manual'
    session_id = obj.get('sessionId') or ''
    ts, day = _stamp(obj.get('timestamp')) or (0, '')
    brain = (session_brains or {}).get(session_id)
    return {
        'ts': ts,
        'day': day,
        'provider': 'claude',
        'engine': entrypoint or 'claude',
        'model': model,
        'project': _last_segment(brain or obj.get('cwd') or ''),
        'session_id': session_id,
        'request_id': message.get('id') or obj.get('uuid'),
        'source': source,
        'activity': _claude_activity(obj, source, session_id, chat_sessions),
        'input': fresh,
        'output': produced,
        'cache_read': cache_hit,
        'cache_create': cache_write,
        'turns': 1,
    }


def _rollout_records(path: str):
    """The JSON objects of a rollout file, skipping blank and undecodable lines."""
    with open(path, encoding='utf-8', errors='replace') as handle:
        for raw in handle:
            raw = raw.strip()
            if not raw:
                continue
            try:
                record = json.loads(raw)
            except Exception:
                continue
            if isinstance(record, dict):
                yield record


def parse_codex_file(path: str) -> dict | None:
    """One Codex rollout file (~/.codex/sessions/**/rollout-*.jsonl) -> a single UsageEvent for the
    whole session, or None when it holds no token_count.

    total_token_usage accumulates over the session, so the record with the HIGHEST total_tokens (the
    final state) is the total. Its input_tokens already include the cached ones, hence fresh input is
    input minus cached. Codex is a helper engine: source 'naota', activity 'chat' (best effort, it is
    not split by background yet).

    `turns` is the number of token_count records: Codex writes one after each model call, so it is the
    real call count. Counting a 200-call session and a 2-call session both as one would put Codex's
    "tokens per turn" off by a factor of a hundred.
    """
    cwd = ''
    model = 'codex'
    calls = 0
    # (total_tokens, total_token_usage, timestamp) of the fullest record so far.
    fullest = None
    try:
        for record in _rollout_records(path):
            payload = record.get('payload')
            if not isinstance(payload, dict):
                payload = {}
            if record.get('type') == 'session_meta':
                cwd = payload.get('cwd') or cwd
            model = record.get('model') or payload.get('model') or model
            if payload.get('type') != 'token_count':
                continue
            totals = (payload.get('info') or {}).get('total_token_usage') or {}
            if not totals:
                continue
            calls += 1
            grand = int(totals.get('total_tokens') or 0)
            if fullest is None or grand >= fullest[0]:
                fullest = (grand, totals, record.get('timestamp'))
    except Exception:
        return None
    if fullest is None:
        return None
    _grand, totals, when = fullest
    cached = int(totals.get('cached_input_tokens') or 0)
    produced = int(totals.get('output_tokens') or 0)
    fresh = max(0, int(totals.get('input_tokens') or 0) - cached)
    if fresh + produced + cached <= 0:
        return None
    ts, day = _stamp(when) or (0, '')
    return {
        'ts': ts,
        'day': day,
        'provider': 'codex',
        'engine': 'codex',
        'model': model,
        'project': _last_segment(cwd),
        'session_id': _last_segment(path).rsplit('.', 1)[0],
        'source': 'naota',
        'activity': 'chat',
        'input': fresh,
        'output': produced,
        'cache_read': cached,
        'cache_create': 0,
        'turns': max(1, calls),
    }
