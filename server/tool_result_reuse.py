"""Smaller tool results inside a turn, with nothing the model needs ever taken away.

Why it pays: a tool result stays in the conversation and is sent again on every later round of
the tool loop, so each byte saved in one result is saved once per remaining round. The ideas come
from code-graph tools that measured where agent tokens go (GitNexus found pretty JSON 45% bigger
than compact JSON, and keeps a "context ledger" so an agent never pays twice for a result).

Part 1, repeated results (`RepeatResults`, API engines). Long loops sometimes repeat a call with
the same arguments: a file read again, a list fetched twice. The call always runs for real, so no
answer rests on stale data. Only when the fresh text is byte for byte the text an earlier call of
the same tool and arguments returned in this turn, and that earlier copy is still whole in the
conversation, does the model get a one-line pointer instead. When the loop later trims the old
copy to fit the context window (engine._gon_ket_qua_cu), `after_trim` puts the full text back into
the newest pointer, so the model ends up holding exactly what it would have held anyway.

Part 2, compact JSON (`compact_json`). A result that is JSON all the way through is re-serialised
without indentation and with real characters instead of \\uXXXX escapes (escaped Vietnamese costs
several tokens a letter). The value is unchanged. Tools whose output a model may quote or edit
exactly (files, terminal output, web pages, skills) are left alone: a reformatted view would make
an exact edit miss.

Part 3, CLI engines (`lean_for_cli`). Claude Code, Codex and the other CLI engines run their own
loop, so Naota never sees their conversation. It does see each call they make to Naota tools and
connections through the hub over HTTP, tagged with the turn's X-Naota-Turn key. Compact JSON
applies there too. Repeats are tracked per turn (`CliRepeatResults`) by a rule that needs no view
of the conversation: a repeat that follows a pointer always comes back whole, since a model that
asks again may have lost the earlier copy; and a turn's record is dropped when its engine
compacts (Claude Code's PreCompact hook via claude_result_reuse, Codex's contextCompaction item).
Left alone: Claude Code's in-process plugin tools (only a hook of unverifiable shape could change
their result), Claude Code re-reading an unchanged file (it already says "File unchanged since
last read") and terminal output.

Everything follows the owner's saving level: Off ("send everything") on the Usage page disables
it, as it does tool result shaping. `mcp.result_repeat_refs` (true/false/"auto") and
NAOTA_RESULT_REPEAT_REFS=0|1 switch part 1 alone, which is how tools/quality_eval.py A/B tests it.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

# A pointer would save almost nothing on a result shorter than this, so it always goes out whole.
REPEAT_MIN_CHARS = 800
# Results shorter than this are not worth parsing for a compact rewrite.
COMPACT_MIN_CHARS = 1200
# The compact form is used only when it is at least this fraction shorter.
COMPACT_MIN_GAIN = 0.05

# Tools whose output is content the model may quote, copy or edit exactly: never reformatted.
CONTENT_TOOLS = frozenset(
    {
        'naota_read_file',
        'naota_write_file',
        'naota_edit_file',
        'naota_search_files',
        'naota_terminal',
        'naota_process',
        'naota_run_command',
        'naota_web_fetch',
        'naota_web_search',
        'naota_use_skill',
        'naota_query',
    }
)

REFERENCE_MARK = '[Naota: identical to another result'
_SAME_CALL = ' of this same {tool} call (same arguments) in this turn'
REFERENCE = (
    f'{REFERENCE_MARK}{_SAME_CALL}, which is kept in full in this conversation.'
    ' Not repeated, to save tokens: use that result.]'
)
# The CLI engine's conversation is hidden from Naota, so its pointer also says how to recover.
CLI_REFERENCE = (
    f'{REFERENCE_MARK}{_SAME_CALL}. Not repeated, to save tokens: use that earlier result.'
    ' If it is no longer in your context, call again with the same arguments and the full'
    ' result comes back.]'
)
CLI_MAX_TURNS = 256  # how many turn records are held; the least recently used goes first
CLI_MAX_ENTRIES = 512  # distinct results remembered inside one turn
CLI_TURN_TTL_S = 6 * 60 * 60

_SWITCH_REFRESH_S = 5
_SWITCH_WORDS = {
    **dict.fromkeys(('1', 'true', 'on', 'yes', 'always'), True),
    **dict.fromkeys(('0', 'false', 'off', 'no', 'never'), False),
}

# One background writer for the savings meter, so a tool call never waits on the log file.
_LOG_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix='naota-reuse-log')
# Turn of the hub request in flight; mcp_hub.handle_http sets it from the X-Naota-Turn header.
HUB_TURN: contextvars.ContextVar = contextvars.ContextVar('naota_hub_reuse_turn', default=None)
_switch_cache = {'ts': 0.0, 'on': True}


def _parse_switch(raw) -> bool | None:
    """True or False for a known on/off spelling; None for anything else, which means "auto"."""
    if isinstance(raw, bool):
        return raw
    return _SWITCH_WORDS.get(str(raw).strip().lower())


def _shaper():
    import tool_result_shaper

    return tool_result_shaper


def _turns():
    import turn_context

    return turn_context


def _or_default(read, default):
    """`read()`, or `default` when it raises.

    Settings, the turn registry and the JSON parser are all optional helpers here: a failure in
    one of them only means "no saving", never a failed tool call."""
    try:
        return read()
    except Exception:  # noqa: BLE001 - see the docstring
        return default


def _shaping_on() -> bool:
    """The owner's master switch for result savings; the Off saving level clears it.

    Unreadable settings leave savings on, the default."""
    return _or_default(lambda: bool(_shaper().settings().get('on')), True)


def repeat_refs_on_cached() -> bool:
    """`repeat_refs_on`, recomputed at most every few seconds because the hub asks per call."""
    stamp = time.time()
    if stamp - _switch_cache['ts'] > _SWITCH_REFRESH_S:
        fresh = repeat_refs_on()
        _switch_cache['ts'], _switch_cache['on'] = stamp, fresh
    return bool(_switch_cache['on'])


def _read_switch_setting():
    import config

    mcp_settings = (config.read_settings() or {}).get('mcp') or {}
    return mcp_settings.get('result_repeat_refs', 'auto')


def _configured_switch() -> bool | None:
    # No readable settings: "auto", so the saving level decides.
    return _parse_switch(_or_default(_read_switch_setting, 'auto'))


def repeat_refs_on() -> bool:
    """Should identical repeats in this turn become pointers? Env, then settings, then shaping."""
    from_env = _parse_switch(os.getenv('NAOTA_RESULT_REPEAT_REFS', ''))
    if from_env is not None:
        return from_env
    configured = _configured_switch()
    return _shaping_on() if configured is None else configured


def note_saving(kind: str, tool: object, raw_chars: int, sent_chars: int) -> None:
    """Log one saving to the hub's sizes file, which feeds the tool-result line on the Usage page.

    The write happens on the worker thread, because callers sit inside the event loop."""
    row = dict(
        ts=time.strftime('%Y-%m-%dT%H:%M:%S'),
        conn_id='naota-turn',
        label='naota',
        tool=str(tool or ''),
        raw_chars=int(raw_chars),
        sent_chars=int(sent_chars),
        shape=kind,
    )

    def append_row():
        # The meter is best effort: a failed write must never reach the tool call.
        with contextlib.suppress(Exception):
            import mcp_hub

            mcp_hub._sizes_append(row)

    # The pool rejects new work while the interpreter shuts down; the line is simply lost then.
    with contextlib.suppress(RuntimeError):
        _LOG_POOL.submit(append_row)


def _parse_with_shaper(text: str):
    shaper = _shaper()
    document = shaper.parse_document(text)
    return (shaper, document) if document is not None else None


def _compact_candidate(text, tool: str, on: bool | None) -> str | None:
    """Compact rewrite of `text`, or None when the result must not or cannot be rewritten."""
    wanted = (
        isinstance(text, str)
        and len(text) >= COMPACT_MIN_CHARS
        and tool not in CONTENT_TOOLS
        and (_shaping_on() if on is None else on)
    )
    found = _or_default(lambda: _parse_with_shaper(text), None) if wanted else None
    return _render_compact(*found) if found else None


def _render_compact(shaper, document) -> str:
    dump = shaper._dumps
    if document.multi:
        return document.prefix + '\n'.join(dump(item) for item in document.data)
    return document.prefix + dump(document.data)


def compact_json(text: str, tool: str = '', on: bool | None = None) -> str:
    """`text` with its JSON written compactly, or `text` itself when unsafe or not worth it."""
    shorter = _compact_candidate(text, tool, on)
    worth_it = shorter is not None and len(shorter) <= len(text) * (1 - COMPACT_MIN_GAIN)
    if worth_it:
        note_saving('compact', tool, len(text), len(shorter))
    return shorter if worth_it else text


def _still_whole(original: dict) -> bool:
    """Is the cell an original was stored in still holding its full text?"""
    held = original['cell'].get(original['key'])
    return isinstance(held, str) and held.startswith(original['text'])


def _drop_oldest(table: OrderedDict, limit: int) -> None:
    """Evict from the front of an ordered table until it holds at most `limit` items."""
    while len(table) > limit:
        table.popitem(last=False)


def _too_short_to_point(text) -> bool:
    return not isinstance(text, str) or len(text) < REPEAT_MIN_CHARS


class _PointerCounts:
    """Counters shared by both repeat trackers, plus the one way they hand out a pointer."""

    def __init__(self) -> None:
        self.reused = self.saved_chars = 0

    def _hand_out_pointer(self, template: str, tool: str, text: str) -> str:
        pointer = template.format(tool=tool)
        self.reused += 1
        self.saved_chars += len(text) - len(pointer)
        note_saving('repeat', tool, len(text), len(pointer))
        return pointer


class RepeatResults(_PointerCounts):
    """What one tool loop has handed the model so far (part 1 of the module docstring).

    For each call: `text_for` chooses the text for a fresh result, the caller stores it in a
    conversation cell (a dict plus a key), and `remember` notes that cell. Call `after_trim`
    after every trim of old results."""

    def __init__(self, enabled: bool | None = None) -> None:
        super().__init__()
        self.enabled = bool(enabled) if enabled is not None else repeat_refs_on()
        # Keyed by (tool, args, text digest) so that when one call later returns other data,
        # pointers handed out for the old text still lead to the old text.
        # Each value: {'cell': dict, 'key': str, 'text': str, 'refs': [(dict, key, pointer)]}.
        self._originals: dict[tuple[str, str, str], dict] = {}
        self._last_pointer_target = None  # original behind the last pointer, read by `remember`
        self.restored = 0

    @staticmethod
    def args_key(args: object) -> str:
        """Stable text form of tool arguments: key order does not matter."""
        try:
            return json.dumps(
                {} if args is None else args,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
                separators=(',', ':'),
            )
        except (TypeError, ValueError):
            return repr(args)

    def _reusable(self, tool, args, text):
        """Lookup key of a whole earlier copy identical to `text`, else None."""
        if not self.enabled or _too_short_to_point(text):
            return None
        lookup = _lookup_key(tool, args, text)
        original = self._originals.get(lookup)
        whole_copy = original is not None and original['text'] == text and _still_whole(original)
        return lookup if whole_copy else None

    def text_for(self, tool: str, args: object, text: str) -> str:
        """`text`, or a pointer when an identical earlier result of this call is still whole."""
        self._last_pointer_target = lookup = self._reusable(tool, args, text)
        return text if lookup is None else self._hand_out_pointer(REFERENCE, tool, text)

    def remember(self, tool: str, args: object, cell: dict, key: str) -> None:
        """Note the conversation cell now holding this call's result; call right after storing."""
        stored = cell.get(key) if self.enabled and isinstance(cell, dict) else None
        if isinstance(stored, str):
            self._note_cell(tool, args, cell, key, stored)

    def _note_cell(self, tool, args, cell: dict, key: str, stored: str) -> None:
        target, self._last_pointer_target = self._last_pointer_target, None
        if stored.startswith(REFERENCE_MARK):
            original = self._originals.get(target) if target else None
            if original is not None:
                original['refs'].append((cell, key, stored))
        elif len(stored) >= REPEAT_MIN_CHARS:
            self._originals[_lookup_key(tool, args, stored)] = dict(
                cell=cell, key=key, text=stored, refs=[]
            )

    def _restore(self, original: dict) -> bool:
        # The newest pointer takes over the full text from now on. Older pointers lie before it,
        # where the next trim would cut it again, so restoring into them would only bounce the
        # text back and forth; without this module those copies would have been cut as well.
        cell, key, pointer = original['refs'].pop()
        original['refs'].clear()
        held = cell.get(key)
        intact = isinstance(held, str) and held.startswith(pointer)
        if intact:
            cell[key] = original['text'] + held[len(pointer) :]
            original['cell'], original['key'] = cell, key
        return intact

    def after_trim(self) -> int:
        """Put the full text back where a trim cut an original that pointers lead to. Returns how many."""
        # Originals with pointers whose own cell no longer holds the full text (none when off).
        cut = (
            original
            for original in self._originals.values()
            if self.enabled and original['refs'] and not _still_whole(original)
        )
        count = sum(map(self._restore, cut))
        self.restored += count
        return count


def _lookup_key(tool, args, text: str) -> tuple[str, str, str]:
    digest = hashlib.sha1(text.encode('utf-8', 'replace')).hexdigest()
    return str(tool or ''), RepeatResults.args_key(args), digest


# --- CLI engines (part 3 of the module docstring) ---------------------------------------


class CliRepeatResults(_PointerCounts):
    """Repeats inside one turn of an engine whose conversation Naota cannot see.

    For each identical result (same tool, arguments and text) the sends alternate: whole, pointer,
    whole, pointer... A model whose engine compacted without telling us therefore gets the text
    back on its next call, and never sees two pointers in a row."""

    def __init__(self) -> None:
        super().__init__()
        # result key -> what was sent last time, 'full' or 'ref'; least recently used first
        self._last_sent: OrderedDict[tuple, str] = OrderedDict()
        self.created = time.monotonic()

    def _next_send(self, lookup) -> str:
        sent = 'ref' if self._last_sent.pop(lookup, None) == 'full' else 'full'
        self._last_sent[lookup] = sent
        _drop_oldest(self._last_sent, CLI_MAX_ENTRIES)
        return sent

    def text_for(self, tool: str, args: object, text: str) -> str:
        repeat = (
            not _too_short_to_point(text)
            and self._next_send(_lookup_key(tool, args, text)) == 'ref'
        )
        return self._hand_out_pointer(CLI_REFERENCE, tool, text) if repeat else text


_CLI_LEDGERS: OrderedDict[str, CliRepeatResults] = OrderedDict()
_CLI_LOCK = threading.Lock()


def _issued_entry(token: str):
    registry = _turns()
    with registry._LOCK:
        return registry._KEYS.get(token)


def _issued_expiry(token: str):
    """Expiry turn_context stamped on a key; None when the key is unknown or the registry is gone."""
    issued = _or_default(lambda: _issued_entry(token), None)
    return issued[1] if issued is not None else None


def turn_id_for_key(key: object) -> str | None:
    """Name one turn from its X-Naota-Turn key: the key plus the expiry turn_context stamped on it.

    A warm engine keeps the same lane key for life and turn_lane re-attaches it to each new turn
    with a fresh expiry, so two turns of one warm process never share a record. A dead or unknown
    key gives None."""
    token = str(key or '').strip()
    expires = _issued_expiry(token) if token else None
    still_valid = expires is not None and not expires < time.time()
    return f'{token}:{expires}' if still_valid else None


def _read_live_keys() -> list:
    binding = _turns()._CURRENT.get()
    alive = binding is not None and binding.alive
    return list(binding.keys) if alive else []


def current_turn_ids() -> list[str]:
    """Names of the turn running in this context, one per live key it issued or attached."""
    # Outside any turn (or with no turn registry) there is nothing to name.
    named = map(turn_id_for_key, _or_default(_read_live_keys, []))
    return [turn_id for turn_id in named if turn_id]


def current_turn_id() -> str | None:
    """The running turn as the hub names it from the key it sent; compaction signals use this
    to drop the right record."""
    return next(iter(current_turn_ids()), None)


def forget_turn(turn_id: object) -> bool:
    with _CLI_LOCK:
        dropped = _CLI_LEDGERS.pop(str(turn_id or ''), None)
    return dropped is not None


def forget_current_turn() -> int:
    """The current turn's engine compacted, so earlier results may be gone: forget them."""
    return len([turn_id for turn_id in current_turn_ids() if forget_turn(turn_id)])


def _ledger_for(turn_id, now: float) -> CliRepeatResults:
    """The turn's record, created on demand and marked most recent; caller holds _CLI_LOCK."""
    for name in [n for n, ledger in _CLI_LEDGERS.items() if now - ledger.created > CLI_TURN_TTL_S]:
        del _CLI_LEDGERS[name]
    ledger = _CLI_LEDGERS.pop(turn_id, None) or CliRepeatResults()
    _CLI_LEDGERS[turn_id] = ledger
    _drop_oldest(_CLI_LEDGERS, CLI_MAX_TURNS)
    return ledger


def cli_text_for(turn_id: str | None, tool: str, args: object, text: str) -> str:
    """`text`, or a pointer when this turn's record says the model already holds the same copy."""
    if turn_id and repeat_refs_on_cached():
        with _CLI_LOCK:
            return _ledger_for(turn_id, time.monotonic()).text_for(tool, args, text)
    return text


def lean_for_cli(text: object, tool: str, args: object, turn_id: str | None = None) -> str:
    """What a CLI engine receives for one Naota tool result: compact JSON, then the repeat check.

    `turn_id` falls back to the turn of the hub request being served."""
    name = str(tool or '')
    compacted = compact_json(str(text), name)
    owner_turn = HUB_TURN.get() if turn_id is None else turn_id
    return cli_text_for(owner_turn, name, args, compacted)
