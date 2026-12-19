"""Claude Code input tokens that bought nothing: the "waste" block on the Usage page.

The owner looked at a third-party "save tokens" kit and asked which of its ideas Naota was missing.
The Usage page already showed how much the prompt cache SAVED, never how much was LOST or why. This
module works that out from data Naota already has: `usage_cli_requests` (usage_index.py) keeps one
row per Claude Code request with its time, model and the tokens it wrote to the cache.

Three causes, all measured rather than estimated:

- **cold**: a request that rewrote a large prefix after the conversation idled past the cache's
  lifetime. On a Claude plan the prompt cache lives one hour after its last use, so the next message
  writes the whole thread again (system prompt, tools, every earlier turn) at write price instead of
  reading it at a tenth of that.
- **model_switch**: a large rewrite right after the model changed within the same conversation.
  Each model has its own cache, so switching throws the warm one away.
- **long**: requests whose context already exceeded LONG_CONTEXT_TOKENS. Not waste in itself (the
  work may need it), but most of the bill sits there, and the share shows whether rotating long
  threads would pay off.

What keeps the numbers honest:
- Only writes of at least MIN_REWRITE_TOKENS count as a rebuild. A new tool result or question also
  writes to the cache, and a few thousand tokens of that is normal growth.
- A conversation's first request is never a rebuild: nothing was warm yet.
- Sub-agent requests (`activity == "subagent"`) carry the parent's session id but have a cache of
  their own, so they are kept out of the sequence; otherwise every hop between parent and sub-agent
  would look like a model switch.
- The idle gap is one hour, the plan cache's lifetime. On an API key Claude Code has a five-minute
  cache, so its cold rebuilds between five and sixty minutes go uncounted: the page errs on the low
  side rather than the high one."""

from collections.abc import Iterable

MIN_REWRITE_TOKENS = 20_000
COLD_GAP_S = 3600
LONG_CONTEXT_TOKENS = 200_000

_CONTEXT_FIELDS = ('input', 'cache_read', 'cache_create')


def _amount(raw) -> int:
    """A non-negative int from anything; junk reads as 0."""
    try:
        number = int(raw or 0)
    except (TypeError, ValueError):
        number = 0
    return number if number > 0 else 0


def _context_size(request: dict) -> int:
    return sum(_amount(request.get(field)) for field in _CONTEXT_FIELDS)


def _sessions(events) -> list[list[dict]]:
    """Main-agent requests grouped per session, each group in time order."""
    grouped: dict[str, list[dict]] = {}
    for request in events or ():
        if not isinstance(request, dict) or request.get('activity') == 'subagent':
            continue
        session = str(request.get('session_id') or '')
        if session and _amount(request.get('ts')) > 0:
            grouped.setdefault(session, []).append(request)
    for requests in grouped.values():
        requests.sort(key=lambda request: _amount(request.get('ts')))
    return list(grouped.values())


def _tally() -> dict:
    return {'count': 0, 'tokens': 0}


def _add(tally: dict, tokens: int) -> None:
    tally['count'] += 1
    tally['tokens'] += tokens


def classify(events: Iterable[dict], start_day: str = '', end_day: str = '') -> dict:
    """Split Claude Code requests across the three causes described above.

    `events` are request payloads as usage_index stores them (`ts`, `day`, `model`, `session_id`,
    `activity`, `input`, `cache_read`, `cache_create`). A request outside [start_day, end_day] is
    never counted, yet it still serves as the PREVIOUS request of the first one inside, so a
    rebuild just after midnight on the period's first day is not missed. An empty bound is no bound."""
    first_day = start_day or ''
    last_day = end_day or ''

    def within(day: str) -> bool:
        if first_day and day < first_day:
            return False
        return not last_day or day <= last_day

    seen = 0
    input_tokens = 0
    cold, switched, long_context = _tally(), _tally(), _tally()
    for requests in _sessions(events):
        previous = None
        for request in requests:
            counted = within(str(request.get('day') or ''))
            size = _context_size(request)
            written = _amount(request.get('cache_create'))
            if counted:
                seen += 1
                input_tokens += size
                if size > LONG_CONTEXT_TOKENS:
                    _add(long_context, size)
                rebuilt = previous is not None and written >= MIN_REWRITE_TOKENS
                if rebuilt:
                    model_now = str(request.get('model') or '')
                    model_before = str(previous.get('model') or '')
                    idle = _amount(request.get('ts')) - _amount(previous.get('ts'))
                    if model_now != model_before:
                        _add(switched, written)
                    elif idle > COLD_GAP_S:
                        _add(cold, written)
            previous = request

    for tally in (cold, switched, long_context):
        tally['pct'] = round(tally['tokens'] * 100.0 / input_tokens, 1) if input_tokens else 0.0
    rules = {
        'min_rewrite_tokens': MIN_REWRITE_TOKENS,
        'cold_gap_min': COLD_GAP_S // 60,
        'long_context_tokens': LONG_CONTEXT_TOKENS,
    }
    return {
        'requests': seen,
        'input_tokens': input_tokens,
        'cold': cold,
        'model_switch': switched,
        'long': long_context,
        'rules': rules,
    }
