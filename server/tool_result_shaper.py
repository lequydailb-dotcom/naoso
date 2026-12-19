"""Turn a connected source's result into what a model actually reads.

Background, measured on a real install on 2026-11-10: ten shop orders arrived as 99,000 to
183,000 characters, ten website posts as 242,000. About a third of that was indentation. Of what
remained, two thirds were key names repeated in every record and one third empty fields. The API
engines cut each result to 8,000 characters (head plus tail), so a model read a total like
"2,738 orders" without one whole order, while the CLI engines received everything and paid for
it in context.

All engines share this module. It tries the cheapest step that works:

  1. An error is passed on word for word.
  2. A small result is passed on word for word.
  3. JSON that fits without its indentation is sent that way, nothing dropped.
  4. Bigger JSON is saved in full (`tool_result_store`). If its records fit once every key name is
     written a single time (a table), all of them go out like that. If not, the model gets a view:
     the envelope (totals, paging markers), the field names, as many WHOLE records as the budget
     holds, and a reference that `naota_query` can follow for the rest. A record is never split.
  5. Big plain text keeps whole lines from the start and the end, plus the same reference.

Whenever something unexpected happens the original text is returned, which is exactly how results
were handled before this module existed.
"""

from __future__ import annotations

import contextvars
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from typing import Any

import tool_result_store

# Same cap the API engines apply to a connection result (engine._clip_tool_result).
INLINE_MAX_DEFAULT = 8000
PREVIEW_BUDGET_DEFAULT = 6000
# Results below this size are left alone; the gain would not justify any risk.
MIN_SHAPE_CHARS = 1200
MAX_PARSE_CHARS = 30_000_000
QUERY_TOOL = 'naota_query'
SOFT_LINE_CHARS = 1200
TABLE_FORMAT = (
    'table: `columns` once, then one row per record, values in column order. A dotted column is a '
    'nested field. null = empty or absent in that record.'
)

# Some servers put a short header ("HTTP 200 OK\n---\n") in front of the JSON. The opening
# bracket is searched for within this many characters, and a view repeats at most this much of it.
_HEADER_LIMIT = 240
_MAX_JSON_VALUES = 5000
_FIELD_LIST_COUNT = 120
_FIELD_LIST_CHARS = 1500
_ENVELOPE_LIMIT = 1200
_TABLE_COLUMN_LIMIT = 160
# A table is used only if it is at least 15% smaller than the records it replaces.
_TABLE_SHRINK = 0.85
# Past this many inline caps a result is not even tried as one complete table.
_WHOLE_TABLE_FACTOR = 12
# How many records a view looks at (field names, the table check, the records shown).
_VIEW_SAMPLE = 500
_SETTINGS_TTL = 5
_WHITESPACE = re.compile(r'[ \t\r\n]*')
_BRACKET = re.compile(r'[{\[]')
# Words NAOTA_TOOL_RESULT_SHAPING understands, and what each one means.
_SWITCH_WORDS = {
    **dict.fromkeys(('1', 'true', 'on', 'yes'), True),
    **dict.fromkeys(('0', 'false', 'off', 'no'), False),
}
_OUTLINE_STEPS = ((3, 200), (2, 160), (1, 100), (0, 60))

# Who reads the result of a tool call made in the current context:
#   ''       internal code (workflow runner, dashboard widget): the tool's output as it is
#   'model'  a model's tool loop: shaped
#   'raw'    naota_query paging through whole results during a model turn: untouched
_READER = contextvars.ContextVar('naota_tool_result_audience', default='')
_settings_cache = {
    'ts': 0.0,
    'on': True,
    'inline': INLINE_MAX_DEFAULT,
    'budget': PREVIEW_BUDGET_DEFAULT,
}


class _read_by:
    """Context manager that sets who reads tool results until the block ends."""

    def __init__(self, reader):
        self._reader = reader
        self._marker = None

    def __enter__(self):
        self._marker = _READER.set(self._reader)

    def __exit__(self, exc_type, exc, tb):
        _READER.reset(self._marker)


def for_model():
    """Inside this block, connection tool results are shaped for a model."""
    return _read_by('model')


def raw_results():
    """Inside this block the hub returns results untouched (naota_query reads whole pages)."""
    return _read_by('raw')


def internal_results():
    """Inside this block the caller is internal again, even in the middle of a model turn, so a
    plugin's own `ctx.call_tool` gets the tool's real output, never a model view or a send
    receipt meant for a model."""
    return _read_by('')


def audience():
    return _READER.get()


@dataclass(frozen=True)
class Shaped:
    """What shape() decided: the text to send, the original size, and which rule applied."""

    text: str
    raw_chars: int
    # internal, raw, error, off, small, same, compact, table, preview or text_preview
    kind: str
    ref: str = ''

    @property
    def sent_chars(self) -> int:
        return len(self.text)


# Kinds whose text is not what the tool itself returned.
CHANGED_KINDS = frozenset(('compact', 'table', 'preview', 'text_preview'))
# Kinds that mean the result went to a model.
MODEL_KINDS = CHANGED_KINDS.union(('error', 'off', 'small', 'same'))


@dataclass(frozen=True)
class Parsed:
    """A result read as JSON: text before it, the value (or values), and whether it was several."""

    prefix: str
    data: Any
    multi: bool = False


# Settings


def _env_switch(name):
    """True or False when the variable spells one of the known words, otherwise None."""
    return _SWITCH_WORDS.get((os.getenv(name) or '').strip().lower())


def _env_bounded(name, default, low, high):
    try:
        number = int(os.getenv(name, '') or default)
    except (TypeError, ValueError):
        return default
    return min(high, max(low, number))


def _shaping_wanted(cfg) -> bool:
    choice = (cfg.get('mcp') or {}).get('result_shaping', 'auto')
    word = str(choice).strip().lower()
    forced_off = choice is False or word in ('false', 'off', '0', 'never')
    forced_on = choice is True or word in ('true', 'on', '1', 'always')
    if forced_off or forced_on:
        return not forced_off
    # "auto": on, unless the owner personally picked the Off saving level.
    picked = (cfg.get('context_runtime') or {}).get('preset_choice') or {}
    by_owner = str(picked.get('source') or '') == 'user'
    return not (by_owner and str(picked.get('level') or '') == 'off')


def _configured_on():
    """The owner's setting `mcp.result_shaping`: "auto" (default), true or false. Auto means on
    unless the owner chose the Off saving level ("Full mode: send everything") themselves. A
    configuration that cannot be read leaves shaping on."""
    try:
        import config

        wanted = _shaping_wanted(config.read_settings())
    except Exception:  # noqa: BLE001
        wanted = True
    return wanted


def settings(force=False):
    """{'on', 'inline', 'budget'}, refreshed at most once every few seconds. The environment
    variable NAOTA_TOOL_RESULT_SHAPING=0|1 wins over the configured choice."""
    stamp = time.time()
    if force or stamp - _settings_cache['ts'] >= _SETTINGS_TTL:
        enabled = _configured_on()
        override = _env_switch('NAOTA_TOOL_RESULT_SHAPING')
        if override is not None:
            enabled = override
        inline = _env_bounded('NAOTA_TOOL_RESULT_INLINE_CHARS', INLINE_MAX_DEFAULT, 2000, 200_000)
        view = _env_bounded(
            'NAOTA_TOOL_RESULT_PREVIEW_CHARS', PREVIEW_BUDGET_DEFAULT, 1500, 100_000
        )
        _settings_cache.update(ts=stamp, on=enabled, inline=inline, budget=min(view, inline - 500))
    return _settings_cache


# Reading JSON


def _dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), default=str)


def _opening_bracket(text):
    hit = _BRACKET.search(text, 0, _HEADER_LIMIT)
    return -1 if hit is None else hit.start()


def _decode_all(text, start):
    """All JSON values from `start` to the end of `text`; None if anything else sits between
    them or there are too many."""
    raw_decode = json.JSONDecoder().raw_decode
    decoded = []
    at = start
    end = len(text)
    try:
        while at < end and len(decoded) <= _MAX_JSON_VALUES:
            item, at = raw_decode(text, at)
            decoded.append(item)
            at = _WHITESPACE.match(text, at).end()
    except (ValueError, RecursionError):
        return None
    return decoded if len(decoded) <= _MAX_JSON_VALUES else None


def parse_document(text):
    """Read the text as ONE JSON value (a short header in front is allowed) or as a run of JSON
    values (some servers print one object per item). None when it is neither."""
    decoded = None
    if isinstance(text, str) and len(text) <= MAX_PARSE_CHARS:
        start = _opening_bracket(text)
        if start >= 0:
            decoded = _decode_all(text, start)
    if decoded and all(isinstance(item, (dict, list)) for item in decoded):
        several = len(decoded) > 1
        return Parsed(text[:start], decoded if several else decoded[0], several)
    return None


def _is_blank(value):
    return value is None or (isinstance(value, (str, list, dict)) and not value)


def lean_copy(value, inside_list=False):
    """Copy `value` leaving out empty fields INSIDE records (anything reached through a list).

    The envelope, reached without passing a list, keeps its empty values: `"data": []` is an
    answer, not noise. List items themselves are never removed, so rows and cells stay put."""
    if isinstance(value, list):
        return [lean_copy(item, True) for item in value]
    if not isinstance(value, dict):
        return value
    copy = {}
    for name, child in value.items():
        cleaned = lean_copy(child, inside_list)
        if not (inside_list and _is_blank(cleaned)):
            copy[name] = cleaned
    return copy


def _approx_size(items):
    """Serialised length of a list: measured when short, estimated from 16 spread-out items when
    long, so a result of several megabytes is not serialised once per candidate list."""
    total = len(items)
    try:
        if total > 24:
            picked = items[:: max(1, total // 16)][:16]
            return int(len(_dumps(picked)) * total / len(picked))
        return len(_dumps(items))
    except (TypeError, ValueError, RecursionError):
        return 0


def _escape_segment(key):
    return str(key).replace('~', '~0').replace('/', '~1')


def _unescape_segment(segment):
    return segment.replace('~1', '/').replace('~0', '~')


def _mostly_records(items):
    """At least 80% of the first 200 items are objects or lists (and the list is not empty)."""
    window = items[:200]
    containers = len([item for item in window if isinstance(item, (dict, list))])
    return len(items) > 0 and containers >= max(1, int(len(window) * 0.8))


def _largest_record_list(data, max_depth=4):
    """(estimated size, json_pointer, list) for the biggest record list, or None.

    Only object keys are followed, never list items, depth first; between two lists of the same
    size, the one met first is kept."""
    leader = None
    todo = [(data, '', 0)]
    while todo:
        node, pointer, depth = todo.pop()
        if isinstance(node, dict):
            if depth < max_depth:
                todo.extend(
                    (child, f'{pointer}/{_escape_segment(name)}', depth + 1)
                    for name, child in node.items()
                    if isinstance(child, (dict, list))
                )
        elif isinstance(node, list) and _mostly_records(node):
            estimate = _approx_size(node)
            if leader is None or estimate > leader[0]:
                leader = (estimate, pointer, node)
    return leader


def find_records(data, max_depth=4):
    """(json_pointer, list) for the biggest list of records (objects or rows), or None. Only
    object keys are walked, never list items, so the pointer can be used as it is."""
    best = _largest_record_list(data, max_depth)
    return best[1:] if best else None


def _descend(node, segment):
    name = _unescape_segment(segment)
    if isinstance(node, dict):
        return node[name]
    if not isinstance(node, list):
        raise KeyError(name)
    return node[int(name)]


def resolve_pointer(data, pointer):
    """The value an RFC 6901 pointer names; KeyError, IndexError or ValueError if there is none."""
    if not pointer:
        return data
    if not pointer.startswith('/'):
        raise ValueError('pointer must start with /')
    target = data
    for segment in pointer.split('/')[1:]:
        target = _descend(target, segment)
    return target


# Summaries


def _short_scalar_list(items):
    try:
        serialised = _dumps(items)
    except (TypeError, ValueError):
        return False
    return len(serialised) <= 200


def _outline_list(items, level, max_level, text_max):
    if not any(isinstance(item, (dict, list)) for item in items):
        return items if _short_scalar_list(items) else f'<list, {len(items)} values>'
    if level >= max_level:
        return f'<list, {len(items)} items>'
    first = outline(items[0], level + 1, max_level, text_max)
    rest = len(items) - 1
    return [first, f'<+{rest} more items>'] if rest else [first]


def outline(value, depth=0, max_depth=2, text_max=160):
    """Same keys, long values summarised: for a record too big to show in full, the model still
    sees every field name and every short value."""
    if isinstance(value, dict):
        if depth < max_depth:
            return {
                key: outline(item, depth + 1, max_depth, text_max) for key, item in value.items()
            }
        return f'<object, {len(value)} keys>'
    if isinstance(value, list) and value:
        return _outline_list(value, depth, max_depth, text_max)
    if not isinstance(value, str) or len(value) <= text_max:
        return value
    head_len = max(20, text_max * 3 // 4)
    return f'{value[:head_len]}... (+{len(value) - head_len} chars)'


def field_names(records):
    """(key names of the object records in the order first seen, how many did not fit)."""
    distinct = {}
    listed = []
    used = 0
    for record in (item for item in records[:_VIEW_SAMPLE] if isinstance(item, dict)):
        for name in (key for key in record if key not in distinct):
            distinct[name] = True
            price = len(str(name)) + 3
            if len(listed) < _FIELD_LIST_COUNT and used + price <= _FIELD_LIST_CHARS:
                listed.append(name)
                used += price
    return listed, max(0, len(distinct) - len(listed))


def _surroundings(data, pointer):
    """What sits next to the record list (totals, paging), summarised and kept small."""
    if not pointer or not isinstance(data, dict):
        return None
    parts = pointer.split('/')
    first = _unescape_segment(parts[1])
    beside = {name: child for name, child in data.items() if name != first}
    inner = data.get(first)
    if len(parts) > 2 and isinstance(inner, dict):
        # Records further down: siblings passed on the way there often carry the paging block.
        nested = _surroundings(inner, '/' + pointer.split('/', 2)[2])
        if nested:
            beside[first] = nested
    summary = outline(beside, 0, 2, 200) if beside else None
    if summary is None or len(_dumps(summary)) <= _ENVELOPE_LIMIT:
        return summary
    # At max_depth 0 outline() returns a one-line string for a dict, so asking it for `.items()`
    # fails here and shape() falls back to the original text. Left that way on purpose: fixing it
    # would change what models have been receiving.
    collapsed = outline(beside, 0, 0, 80)
    smaller = dict(collapsed.items())
    if len(_dumps(smaller)) <= _ENVELOPE_LIMIT:
        return smaller
    return {'keys': list(beside)[:60]}


def _read_more_note(ref):
    return (
        f'Partial view. The FULL result is stored as ref {ref}. '
        f'Read more with {QUERY_TOOL}(ref="{ref}", fields=[...], offset=N, limit=N) '
        f'or compute over ALL records with {QUERY_TOOL}(ref="{ref}", sql="SELECT ..."). '
        'Do not call the source tool again for the same data. Empty fields are omitted.'
    )


# Tables


class _NotTabular(Exception):
    """The records cannot become one table (clashing dotted names, or too many columns)."""


def _flatten_into(record, prefix, depth, flat):
    """Write `record` into `flat` under dotted names. Raises _NotTabular when two different
    fields would end up with the same dotted name (a key that contains a dot next to a nested
    object): a table could not keep them apart."""
    for name, child in record.items():
        column = f'{prefix}{name}'
        if isinstance(child, dict) and child and depth < 2:
            _flatten_into(child, column + '.', depth + 1, flat)
        elif column in flat:
            raise _NotTabular(column)
        else:
            flat[column] = child


def to_table(records):
    """Object records as (columns, rows); None when a table would not help.

    Key names are two thirds of a compact record (measured). Writing them once as column names
    makes the same data much smaller, so far more WHOLE records fit in what a model sees. Nothing
    is lost: nested objects become dotted columns and a list stays a list in its cell."""
    if not records or not all(isinstance(record, dict) for record in records):
        return None
    order: dict = {}
    flattened = []
    try:
        for record in records:
            flat: dict = {}
            _flatten_into(record, '', 0, flat)
            order.update(dict.fromkeys(flat))
            if len(order) > _TABLE_COLUMN_LIMIT:
                raise _NotTabular('too many columns')
            flattened.append(flat)
    except _NotTabular:
        return None
    names = list(order)
    return names, [[flat.get(name) for name in names] for flat in flattened]


def _replace_at(data, pointer, value):
    """Shallow copy of `data` with the node at `pointer` replaced by `value` (the path crosses
    object keys only)."""
    if not pointer:
        return value
    *path, leaf = [_unescape_segment(segment) for segment in pointer.split('/')[1:]]
    top = dict(data)
    parent = top
    for name in path:
        child = dict(parent[name])
        parent[name] = child
        parent = child
    parent[leaf] = value
    return top


def _header_text(prefix):
    return prefix.strip()[:_HEADER_LIMIT]


def build_table(lean, ref, raw_chars, limit, prefix=''):
    """The WHOLE result with its record list rewritten as a table; None when that is not smaller
    or still too big.

    This step sits between "compact JSON fits" and "send a partial view": every record is still
    present, so the model needs no extra call."""
    located = find_records(lean)
    tabled = to_table(located[1]) if located else None
    if tabled is None:
        return None
    pointer, records = located
    names, values = tabled
    if len(_dumps(names)) + len(_dumps(values)) > _TABLE_SHRINK * len(_dumps(records)):
        return None
    head = {
        'ref': ref,
        'view': 'complete',
        'original_chars': raw_chars,
        'records_at': pointer or '/',
        'records_in_result': len(records),
        'format': TABLE_FORMAT,
        'note': f'All records are shown. To compute over them use {QUERY_TOOL}'
        f'(ref="{ref}", sql="SELECT ...").',
    }
    header = _header_text(prefix)
    if header:
        head['text_before_result'] = header
    body = _replace_at(lean, pointer, {'columns': names, 'rows': values})
    rendered = _dumps({'naota_stored_result': head, 'result': body})
    return rendered if len(rendered) <= limit else None


# Partial views


def _take_while_fits(items, room, measure):
    """The leading items whose `measure` sizes add up to no more than `room`, and the room left."""
    count = 0
    while count < len(items) and (cost := measure(items[count])) <= room:
        room -= cost
        count += 1
    return items[:count], room


def _line_size(value):
    return 1 + len(_dumps(value))


def _squeezed(record, room):
    """Outline of the first record, made flatter and then reduced to its keys until it fits."""
    summary = outline(record)
    if _line_size(summary) <= room:
        return summary
    summary = outline(record, 0, 0, 80)
    if _line_size(summary) > room and isinstance(record, dict):
        summary = {'keys': list(record)[:80]}
    return summary


def _outline_records(records, room):
    """Records in outline form while they fit. Rather than leave the view empty, the first one
    is squeezed further (a flatter outline, then only its keys)."""
    shown = []
    for record in records:
        summary = _squeezed(record, room) if not shown else outline(record)
        cost = _line_size(summary)
        if cost > room:
            break
        room -= cost
        shown.append(summary)
    return shown


def _table_view(view, head, records, sizes, room):
    """The view with its records written as a table, when dense regular records make it pay."""
    tabled = to_table(records)
    if tabled is None:
        return None
    names, values = tabled
    probe = min(50, len(values))
    header_chars = len(_dumps(names))
    pays_off = header_chars + len(_dumps(values[:probe])) <= _TABLE_SHRINK * sum(sizes[:probe])
    usable = room - header_chars - 60 - len(TABLE_FORMAT)
    fitting = _take_while_fits(values, usable, _line_size)[0] if pays_off else []
    if len(fitting) < 2:
        return None
    for unused in ('fields', 'fields_not_listed'):
        head.pop(unused, None)
    head.update(shown_records=len(fitting), shown_as='table', format=TABLE_FORMAT)
    view.pop('records')
    view.update(columns=names, rows=fitting)
    return _dumps(view)


def _records_view(head, data, pointer, all_records, budget):
    sample = lean_copy(all_records[:_VIEW_SAMPLE], True)
    listed, unlisted = field_names(sample)
    head.update(records_at=pointer or '/', records_in_result=len(all_records))
    if listed:
        head['fields'] = listed
        if unlisted:
            head['fields_not_listed'] = unlisted
    view = {'naota_stored_result': head}
    envelope = _surroundings(data, pointer)
    if envelope:
        view['envelope'] = envelope
    # Reserve the key now so its cost is part of the room; it is filled in at the end.
    view['records'] = []
    room = budget - len(_dumps(view)) - 40
    sizes = [len(_dumps(record)) for record in sample[:50]]
    roomy = 2 * (sum(sizes) / max(1, len(sizes))) <= room
    if roomy:
        tabled = _table_view(view, head, sample, sizes, room)
        if tabled is not None:
            return tabled
    shown = _take_while_fits(sample, room, _line_size)[0] if roomy else []
    style = 'full' if shown else 'outline'
    if style == 'outline':
        shown = _outline_records(sample, room)
    head.update(shown_records=len(shown), shown_as=style)
    view['records'] = shown
    return _dumps(view)


def _document_view(head, data, budget):
    """No single record list dominates: show the shape of the whole document, coarser each time
    until it fits, and in the end only its top-level keys."""
    trimmed = lean_copy(data)
    outline_head = dict(head, shown_as='outline')
    for depth, text_max in _OUTLINE_STEPS:
        shape_text = _dumps(
            {'naota_stored_result': outline_head, 'document': outline(trimmed, 0, depth, text_max)}
        )
        if len(shape_text) <= budget:
            return shape_text
    top = list(trimmed)[:100] if isinstance(trimmed, dict) else f'<list, {len(trimmed)} items>'
    return _dumps({'naota_stored_result': dict(head, shown_as='keys'), 'document': top})


def build_preview(parsed, data, ref, raw_chars, budget, total_size=0):
    """The view a model reads instead of a big JSON result; always valid JSON.

    `data` is the parsed result as it arrived. Only the first records are cleaned and examined,
    so building a view costs the same however many megabytes the result has. `total_size` is the
    compact size when the caller already measured it."""
    head = dict(ref=ref, original_chars=raw_chars, note=_read_more_note(ref))
    header = _header_text(parsed.prefix)
    if header:
        head['text_before_result'] = header
    biggest = _largest_record_list(data)
    overall = total_size or len(_dumps(data))
    if not biggest or biggest[0] * 2 < overall:
        return _document_view(head, data, budget)
    return _records_view(head, data, biggest[1], biggest[2], budget)


def _break_long(line, width):
    rest = line
    while len(rest) > width:
        gap = rest.rfind(' ', width // 2, width)
        cut = gap + 1 if gap > 0 else width
        yield rest[:cut]
        rest = rest[cut:]
    yield rest


def soft_lines(text, width=SOFT_LINE_CHARS):
    """Lines of `text`; a line longer than `width` is broken at a space near the limit.

    The preview and naota_query count lines the same way, so even a result that is one enormous
    line (minified HTML, a non-JSON export) can be read from start to end by line number."""
    pieces = []
    for raw_line in text.splitlines():
        pieces.extend(_break_long(raw_line, width))
    return pieces


def _text_banner(text, ref, line_count):
    return (
        f'[naota_stored_result ref={ref} original_chars={len(text)} lines={line_count}] '
        'Partial view. The FULL text is stored. '
        f'Read more with {QUERY_TOOL}(ref="{ref}", search="words") or '
        f'{QUERY_TOOL}(ref="{ref}", offset=LINE, limit=N). '
        'Do not call the source tool again for the same data.'
    )


def build_text_preview(text, ref, budget):
    """Whole lines from the start and the end of a big non-JSON result, plus the reference."""
    numbered = soft_lines(text)
    banner = _text_banner(text, ref, len(numbered))
    space = max(400, budget - len(banner) - 80)
    head_room, tail_room = int(space * 0.7), int(space * 0.3)

    def cost(line):
        return len(line) + 1

    opening = _take_while_fits(numbered, head_room, cost)[0]
    if not opening:
        # Cannot happen once lines are softened; kept only as a guard.
        return '\n'.join(
            [banner, '--- start ---', text[:head_room], '--- end ---', text[-tail_room:]]
        )
    shown_head = len(opening)
    closing = _take_while_fits(numbered[shown_head:][::-1], tail_room, cost)[0][::-1]
    tail_start = len(numbered) - len(closing)
    out = [banner, f'--- lines 1-{shown_head} ---']
    out.extend(opening)
    skipped = tail_start - shown_head
    if skipped > 0:
        out.append(f'--- {skipped} lines not shown ---')
    if closing:
        out.append(f'--- lines {tail_start + 1}-{len(numbered)} ---')
        out.extend(closing)
    return '\n'.join(out)


def _reports_error(data):
    try:
        from tool_result_view import _has_error

        failed = bool(_has_error(data))
    except Exception:  # noqa: BLE001
        failed = False
    return failed


# Entry point


def _shape_text(text, raw_chars, inline, budget, can_read_back, saved):
    """A result that is not JSON: as it is when it fits, otherwise its first and last lines."""
    if not can_read_back or raw_chars <= inline:
        return Shaped(text, raw_chars, 'same')
    saved_ref = tool_result_store.put(text, kind='text', **saved)
    if not saved_ref:
        return Shaped(text, raw_chars, 'same')
    return Shaped(build_text_preview(text, saved_ref, budget), raw_chars, 'text_preview', saved_ref)


def _shape_for_model(text, raw_chars, current, tool, conn_id, scope, can_read_back):
    inline = int(current['inline'])
    budget = int(current['budget'])
    saved = {'scope': scope, 'tool': tool, 'conn_id': conn_id}
    document = parse_document(text)
    if document is None:
        return _shape_text(text, raw_chars, inline, budget, can_read_back, saved)
    # Only a result small enough to send whole is searched for an error.
    if raw_chars <= inline and _reports_error(document.data):
        return Shaped(text, raw_chars, 'error')
    # A fitting result only loses its indentation, empty fields stay, so a document the model
    # reads, edits and saves back (a workflow, a config) comes through complete.
    dense = document.prefix + _dumps(document.data)
    unchanged = len(dense) >= raw_chars
    if unchanged:
        dense = text
    if not can_read_back or len(dense) <= inline:
        return Shaped(dense, raw_chars, 'same' if unchanged else 'compact')
    saved_ref = tool_result_store.put(text, kind='json', **saved)
    if not saved_ref:
        return Shaped(dense, raw_chars, 'compact')
    # Tables and views leave out empty fields inside records and say so; the saved copy keeps
    # them. A table shrinks a result at most about ten times, so a much larger one goes to a view.
    if len(dense) <= _WHOLE_TABLE_FACTOR * inline:
        table = build_table(lean_copy(document.data), saved_ref, raw_chars, inline, document.prefix)
        if table is not None:
            return Shaped(table, raw_chars, 'table', saved_ref)
    view = build_preview(document, document.data, saved_ref, raw_chars, budget, len(dense))
    if len(view) <= inline:
        return Shaped(view, raw_chars, 'preview', saved_ref)
    # Not expected; trading one cut-off for another would be no better.
    tool_result_store.delete(saved_ref)
    return Shaped(dense, raw_chars, 'compact')


def shape(result, *, tool='', conn_id='', scope='', can_read_back=True):
    """What the hub hands the model for one tool result. Never raises.

    With can_read_back=False (the caller has no naota_query) the result may be compacted but is
    never replaced by a view, since nobody could follow the reference."""
    body = result if isinstance(result, str) else str(result)
    size = len(body)
    try:
        if body.lstrip()[:6] == 'ERROR:':
            return Shaped(body, size, 'error')
        reader = _READER.get()
        if reader != 'model':
            return Shaped(body, size, 'raw' if reader == 'raw' else 'internal')
        current = settings()
        if not current['on']:
            return Shaped(body, size, 'off')
        if size < MIN_SHAPE_CHARS:
            return Shaped(body, size, 'small')
        return _shape_for_model(body, size, current, tool, conn_id, scope, can_read_back)
    except Exception as exc:  # noqa: BLE001 - shaping is only an optimisation
        print(
            f'[tool results] shaping skipped for {tool}: {type(exc).__name__}: {exc}',
            file=sys.stderr,
        )
        return Shaped(body, size, 'same')
