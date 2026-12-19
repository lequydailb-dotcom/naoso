"""Stream Claude Code answers to the chat word by word instead of a paragraph at a time.

Background: `claude_sdk_engine.map_message` emits a `text` event only for a COMPLETE
AssistantMessage, so the dashboard received whole paragraphs, while Codex forwards every
`item/agentMessage/delta` as a small `text` event. The engine already requests partial messages
from Claude Code (`include_partial_messages`, enabled along with `include_hook_events` for the
completion watch); the deltas came in as StreamEvent and were thrown away.

claude_sdk_engine.py itself is frozen by the native qualification evidence (see
plan_limits.cai_vao_claude_sdk), so instead its module-level `map_message` is wrapped, like the
cache counter and the plan meter already do:
- a root StreamEvent carrying a `text_delta` turns into a `text` event holding only that piece;
- the complete AssistantMessage arriving afterwards drops text that already streamed (exact
  match) or keeps just the unstreamed remainder (prefix match). Text that matches nothing is
  passed on unchanged, so a lost delta never costs words. Tool calls, tool results and the final
  event are not touched;
- stream events of sub-agents (parent_tool_use_id set) are ignored, so their AssistantMessage
  text goes through as before.

A CLI that sends no StreamEvent (older or bundled builds) sees no change: nothing gets dropped.
Set `NAOTA_CLAUDE_STREAM_TEXT=0` to switch the streaming off.

Since 2026-11-16 a fresh text block that follows earlier text in the same turn begins a new
paragraph (`text_breaks.lead`); text from before and after a tool call used to arrive glued
together ("... cần đăng nhập.Xong mục 3"). A block counts as fresh at its `content_block_start`,
at its first delta when no start was seen, and when a complete AssistantMessage carries text that
never streamed. The remainder of a partly streamed block is not fresh."""

from __future__ import annotations

import functools
import os
from threading import Lock

import text_breaks

_LOCK = Lock()
# Per session id: "msg" is the id of the root message now streaming, "blocks" maps block index
# to its text so far, "tail" holds the last characters shown this turn, and "fresh" the indexes
# that started without any text yet.
_STATE: dict[str, dict] = {}
_SESSION_LIMIT = 256
_TAIL_CHARS = 4
_OFF_VALUES = frozenset(('0', 'false', 'off', 'no'))


def _enabled() -> bool:
    setting = os.environ.get('NAOTA_CLAUDE_STREAM_TEXT') or '1'
    return setting.strip().lower() not in _OFF_VALUES


def _session_of(msg) -> str:
    return str(getattr(msg, 'session_id', '') or '')


def _session_state(sid: str) -> dict:
    """The stream state of a session, created on first use (oldest session evicted when full)."""
    found = _STATE.get(sid)
    if found is not None:
        return found
    if len(_STATE) >= _SESSION_LIMIT:
        del _STATE[next(iter(_STATE))]
    created = {'msg': None, 'blocks': {}, 'tail': '', 'fresh': set()}
    _STATE[sid] = created
    return created


def _emit(state: dict, text: str, starts_block: bool) -> dict:
    """A `text` event for `text`; a block starting after earlier text gets a paragraph break."""
    prefix = text_breaks.lead(state['tail'], text) if starts_block else ''
    shown = prefix + text
    state['tail'] = (state['tail'] + shown)[-_TAIL_CHARS:]
    return {'type': 'text', 'content': shown}


def _message_start(sid: str, event: dict) -> list:
    state = _session_state(sid)
    state['msg'] = (event.get('message') or {}).get('id')
    state['blocks'] = {}
    state['fresh'] = set()
    return []


def _block_start(sid: str, event: dict) -> list:
    block = event.get('content_block') or {}
    if block.get('type') != 'text':
        return []
    state = _session_state(sid)
    index = event.get('index', 0)
    opening = str(block.get('text') or '')
    state['blocks'][index] = opening
    if not opening:
        state['fresh'].add(index)
        return []
    return [_emit(state, opening, True)]


def _block_delta(sid: str, event: dict) -> list:
    delta = event.get('delta') or {}
    if delta.get('type') != 'text_delta':
        return []
    addition = str(delta.get('text') or '')
    if not addition:
        return []
    state = _session_state(sid)
    index = event.get('index', 0)
    blocks = state['blocks']
    # A delta opens a block when its start carried no text, or when no start was seen at all.
    opens = index in state['fresh'] or index not in blocks
    state['fresh'].discard(index)
    blocks[index] = blocks.get(index, '') + addition
    return [_emit(state, addition, opens)]


_STREAM_HANDLERS = {
    'message_start': _message_start,
    'content_block_start': _block_start,
    'content_block_delta': _block_delta,
}


def _stream_pieces(msg) -> list:
    """Text events for one root StreamEvent (sub-agent events yield nothing)."""
    event = getattr(msg, 'event', None) or {}
    if getattr(msg, 'parent_tool_use_id', None) or not isinstance(event, dict):
        return []
    handler = _STREAM_HANDLERS.get(event.get('type'))
    if handler is None:
        return []
    sid = _session_of(msg)
    with _LOCK:
        return handler(sid, event)


def _belongs_to(state, message_id) -> bool:
    """Whether the streamed blocks in `state` are pieces of this message."""
    if not state or not state['blocks']:
        return False
    streaming_id = state['msg']
    # Another message is streaming when both ids are known and differ.
    return not (message_id and streaming_id and message_id != streaming_id)


def _unshown_part(state: dict, pending: list, content: str):
    """The text event still to show for `content`, or None when the stream already showed it all.

    A matched streamed piece is taken out of `pending` so it is not matched twice."""
    prior = next((text for text in pending if content.startswith(text)), None)
    if prior is None:
        # Nothing streamed for this text: it is a block of its own.
        return _emit(state, content, True)
    pending.remove(prior)
    remainder = content[len(prior) :]
    # Only the start of this block streamed; show the rest.
    return _emit(state, remainder, False) if remainder else None


def _without_streamed_text(msg, events: list) -> list:
    """Remove from a complete AssistantMessage the text the stream has already shown."""
    if getattr(msg, 'parent_tool_use_id', None):
        return events
    sid = _session_of(msg)
    with _LOCK:
        known = _STATE.get(sid)
        streamed = _belongs_to(known, getattr(msg, 'message_id', None))
        state = known or _session_state(sid)
        pending = []
        if streamed:
            pending = [text for _, text in sorted(state['blocks'].items()) if text]
        kept = []
        for event in events:
            if not isinstance(event, dict) or event.get('type') != 'text':
                kept.append(event)
            else:
                shown = _unshown_part(state, pending, str(event.get('content') or ''))
                if shown is not None:
                    kept.append({**event, **shown})
        if streamed:
            # Claude Code may send one AssistantMessage per block under the same id, so each
            # streamed block is used up once it has been matched.
            state['blocks'] = {i: t for i, t in state['blocks'].items() if t in pending}
    return kept


def _locked(fn):
    @functools.wraps(fn)
    def guarded(*args):
        with _LOCK:
            return fn(*args)

    return guarded


@_locked
def _forget_session(msg) -> None:
    _STATE.pop(_session_of(msg), None)


@_locked
def _turn_started(msg) -> None:
    """The `init` system message opens a turn; nothing is shown yet, so no break is needed."""
    data = getattr(msg, 'data', None) or {}
    if getattr(msg, 'subtype', '') == 'init' and isinstance(data, dict):
        _STATE.pop(str(data.get('session_id') or ''), None)


def _wrapper_chain(fn):
    """fn, then each function it wraps (followed through `__wrapped__`)."""
    while fn is not None:
        yield fn
        fn = getattr(fn, '__wrapped__', None)


def _already_wrapped(fn) -> bool:
    return any(getattr(layer, '_stream_text', False) for layer in _wrapper_chain(fn))


def cai_vao_claude_sdk() -> bool:
    """Wrap claude_sdk_engine.map_message; calling again (or under other wrappers) adds nothing."""
    import claude_sdk_engine as engine

    if _already_wrapped(engine.map_message):
        return True
    inner = engine.map_message

    def map_message(msg):
        result = inner(msg)
        kind = type(msg).__name__
        try:
            if kind == 'StreamEvent':
                # With streaming off no pieces are added, but paragraph breaks still work.
                if not _enabled():
                    return result
                return result[0] + _stream_pieces(msg), result[1]
            if kind == 'AssistantMessage':
                return _without_streamed_text(msg, result[0]), result[1]
            if kind == 'SystemMessage':
                _turn_started(msg)
            elif kind == 'ResultMessage':
                _forget_session(msg)
        except Exception:  # noqa: BLE001 - live text is a bonus; a turn must never fail over it
            pass
        return result

    map_message._stream_text = True
    map_message.__wrapped__ = inner
    engine.map_message = map_message
    return True
