"""A small in-memory log of the startup requests Claude sends to the MCP hub.

On start Claude Code connects to the Naota hub (`/hub/mcp`) and sends `initialize` and then
`tools/list` before it accepts any work. When that startup times out, the deciding question
is whether Claude reached the hub at all:

  - no request arrived: Claude is stuck before the hub (login, network, self-update), so no
    MCP source can be the cause;
  - requests arrived but the hub answered slowly or never: tool discovery is to blame;
  - requests arrived and the hub answered quickly: the hub is fine and the delay is elsewhere.

Engine and hub share one process, so a bounded in-memory ring is all it takes: no
dependencies, no I/O."""

import time
from collections import deque
from dataclasses import dataclass

# The only two calls Claude makes before taking work; tools/call is not part of startup.
_TRACKED = frozenset({'initialize', 'tools/list'})
_KEEP = 64


@dataclass
class _Request:
    method: str
    started: float
    took: float | None = None


_EVENTS: deque[_Request] = deque(maxlen=_KEEP)


def begin(method_name):
    """Note that a hub request started; returns the handle for `end`, or None when untracked."""
    request = _Request(method_name, time.time()) if method_name in _TRACKED else None
    if request is not None:
        _EVENTS.append(request)
    return request


def end(handle):
    """Mark a request from `begin` as answered. Passing None is harmless."""
    if handle is not None and handle.took is None:
        handle.took = time.time() - handle.started


def since(start):
    """Summarise tracked requests that started at or after `start` (epoch seconds).

    Keys: called (bool); init_s and list_s (slowest finished duration of `initialize` and of
    `tools/list`, or None); pending (the longest-waiting unanswered method, or None) and
    pending_s (how long it has waited, 0.0 when nothing is pending)."""
    moment = time.time()
    summary = {'called': False, 'init_s': None, 'list_s': None, 'pending': None, 'pending_s': 0.0}
    for request in [item for item in _EVENTS if item.started >= start]:
        summary['called'] = True
        if request.took is None:
            waited = moment - request.started
            if summary['pending'] is None or waited > summary['pending_s']:
                summary['pending'] = request.method
                summary['pending_s'] = waited
        else:
            slot = 'init_s' if request.method == 'initialize' else 'list_s'
            best = summary[slot]
            summary[slot] = request.took if best is None else max(best, request.took)
    return summary
