"""Turn Codex token notifications into per-request records, apart from turn totals and context size."""

_FIELDS = ('input', 'cache', 'output')
_CAMEL_KEYS = ('inputTokens', 'cachedInputTokens', 'outputTokens')
_SNAKE_KEYS = ('input_tokens', 'cached_input_tokens', 'output_tokens')


def _read_counters(value: dict, camel: bool = True) -> dict[str, int]:
    """Read the three counters of a Codex usage object; missing or negative values become 0."""
    source_keys = _CAMEL_KEYS if camel else _SNAKE_KEYS
    return {field: max(0, int(value.get(key) or 0)) for field, key in zip(_FIELDS, source_keys)}


class CodexUsage:
    """Accumulates one turn's usage from Codex's cumulative counters.

    Comparing the running total with the previous one filters out repeated notifications and
    ones that only report limits. A request counts as verified when its `last` figures match
    the change in the total. A resumed thread with no known starting total cannot prove its
    first sample complete, so the turn is then marked incomplete."""

    def __init__(self, baseline: dict | None = None):
        self.previous: dict | None = baseline
        # Without a known starting total the first sample cannot be proven complete.
        self.complete = self.previous is not None
        self.events: int = 0
        self.requests: list[dict] = []
        self.input = 0
        self.cache = 0
        self.output = 0
        self.last_input: int | None = None

    def _change(self, total, last) -> tuple[dict, bool]:
        """Tokens this notification adds, and whether the total backs them up exactly."""
        if total is None or self.previous is None:
            return last, False
        change = {field: total[field] - self.previous[field] for field in total}
        if min(change.values(), default=0) < 0:
            return last, False
        return change, change == last

    def observe(self, usage: dict[str, dict]) -> None:
        self.events += 1
        last = _read_counters(usage.get('last') or {})
        total = _read_counters(usage['total']) if usage.get('total') else None
        repeated = total is not None and total == self.previous
        if repeated:
            return  # a repeat, or a notice carrying only limits
        change, verified = self._change(total, last)
        if not verified:
            self.complete = False
        self.previous = total
        if not any(change.values()):
            return
        self.input += change['input']
        self.cache += change['cache']
        self.output += change['output']
        if last['input'] > 0:
            self.last_input = last['input']
        record = dict(change)
        record['uncached'] = max(0, change['input'] - change['cache'])
        record['verified_request'] = verified
        record['last_request_input'] = last['input']
        self.requests.append(record)

    def summary(self) -> dict[str, object]:
        verified_count = sum(entry['verified_request'] for entry in self.requests)
        return {
            'scope': 'turn',
            'source': 'codex_app_server',
            'estimated': False,
            'input': self.input,
            'cache': self.cache,
            'uncached': max(0, self.input - self.cache),
            'output': self.output,
            'usage_event_count': self.events,
            'request_count': len(self.requests) if self.complete else None,
            'verified_request_count': verified_count,
            'complete': self.complete,
            'last_request_input': self.last_input,
        }
