"""`naota_query`, the hub side of `tool_result_query`.

A call names where the data comes from and how to look at it.

Where from: `ref` points at a result the hub already stored (a large result's notice gives it).
`tool` + `args` names a read-only connection tool; this module calls it page after page through
the same guarded route a direct call takes (permission, audit, rate limit) and keeps every page
as one dataset under a fresh ref.

How to look: `sql`, or `fields`/`offset`/`limit`, or `search` for text, or `describe`.

The tool sits in the core list, never behind the tool search: a stored result's notice names it,
so a model has to be able to follow that notice in one step. That is also why its schema stays
small and fixed. A source must be a READ tool, since paging through a writing tool would repeat
the write.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from fnmatch import fnmatch
from typing import Optional

import tool_result_query as query
import tool_result_shaper as shaper
import tool_result_store as store

TOOL = shaper.QUERY_TOOL

# SQL gets two threads of its own, so a slow query queues behind other queries and never in
# front of the server's general workers.
_SQL_WORKERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix='naota-query')

# A shop source hands out ten orders per page, so one month already runs to hundreds of pages.
_PAGE_CAP_DEFAULT = 200
_PAGE_CAP_RANGE = (1, 500)
_WALK_SECONDS = 240
_DATASET_CHAR_CAP = 20_000_000
_DATASET_ROW_CAP = 250_000

# Argument names that move a source to its next page, by paging style. Looked up in this order.
_PAGING_NAMES = dict(
    page=('page_number', 'page', 'page_no', 'pagenumber', 'page_num', 'pageno'),
    offset=('offset', 'skip', 'start'),
    cursor=(
        'cursor',
        'page_token',
        'pagetoken',
        'next_cursor',
        'after',
        'starting_after',
        'next_page_token',
    ),
)

# Fields of a dataset's meta that travel back with an answer.
_SOURCE_KEYS = ('source_tool', 'pages_read', 'complete', 'reported_total', 'note')

# Every turn of a brain with a connected source pays for this text again, so it stays terse. The
# notice inside a stored result spells out the exact call anyway.
DESCRIPTION = (
    'Read or compute over a LARGE tool result without loading it. Source: `ref` (from a stored-result notice) or '
    '`tool`+`args` (a read-only connection tool; `pages`=N reads N pages into one dataset and returns a ref; ask '
    'the source for big pages and only the fields you need). View: `sql` = one SQLite SELECT on table `records` '
    '(nested object -> parent_child columns; list-of-objects field -> table records_<field>, join _record = '
    'records._row) for every total, count, grouping or top-N; or `fields`+`offset`+`limit` to read records; '
    '`search` for a text result; `describe`=true lists columns.'
)


def _typed(kind: str, **extra) -> dict:
    return dict(type=kind, **extra)


SCHEMA = _typed(
    'object',
    properties=dict(
        ref=_typed('string'),
        tool=_typed('string'),
        args=_typed('object'),
        pages=_typed('integer'),
        page_param=_typed(
            'string', description="the tool's page/offset/cursor argument, if not detected"
        ),
        path=_typed(
            'string',
            description='JSON pointer to the record list, e.g. /data; or to one long text '
            'or object inside the result (e.g. /answer), read with `search` or `offset`/`limit`',
        ),
        sql=_typed('string'),
        fields=_typed('array', items=_typed('string')),
        offset=_typed('integer'),
        limit=_typed('integer'),
        search=_typed('string'),
        describe=_typed('boolean'),
        max_chars=_typed('integer'),
    ),
)

# A tool name that says it reads: the verb must stand alone between separators or the name's ends.
_READ_VERBS = (
    'get',
    'list',
    'search',
    'find',
    'read',
    'fetch',
    'query',
    'lookup',
    'show',
    'view',
    'count',
    'stats?',
    'statistics?',
    'analytics',
    'report',
    'summary',
    'describe',
    'export',
    'check',
    'browse',
    'history',
)
_READ_VERB = re.compile(r'(^|[_\-.])(' + '|'.join(_READ_VERBS) + r')([_\-.]|$)', re.I)


def _page_cap() -> int:
    """Most pages one call may read: NAOTA_QUERY_MAX_PAGES, held inside 1..500."""
    low, high = _PAGE_CAP_RANGE
    wanted = _as_int(os.getenv('NAOTA_QUERY_MAX_PAGES', '') or _PAGE_CAP_DEFAULT, _PAGE_CAP_DEFAULT)
    return max(low, min(high, wanted))


def _as_int(value, fallback: int) -> int:
    with contextlib.suppress(TypeError, ValueError):
        return int(value)
    return fallback


def _failure(message: str) -> str:
    return 'ERROR: ' + message


def _unknown_ref(ref: str) -> str:
    hours = store.ttl_seconds() // 3600
    return _failure(
        f"ref '{ref}' is unknown or has expired (stored results live about {hours} "
        'hours). Call the source tool again to get a new one.'
    )


def _is_count(value) -> bool:
    """A real integer from the source; JSON booleans are ints in Python and do not count."""
    return isinstance(value, int) and not isinstance(value, bool)


def _conn_id(entry: dict) -> str:
    return str((entry.get('conn') or {}).get('id') or '')


def _picked(meta: dict) -> dict:
    return {key: meta[key] for key in _SOURCE_KEYS if key in meta}


# Dotted argument paths ("filter.page") -------------------------------------------------------


def _read_dotted(args: dict, dotted: str):
    current = args
    for step in dotted.split('.'):
        current = current.get(step) if isinstance(current, dict) else None
    return current


def _with_dotted(args: dict, dotted: str, value) -> dict:
    """A deep copy of `args` with `dotted` set, creating the dicts on the way."""
    updated = json.loads(json.dumps(args))
    *parents, leaf = dotted.split('.')
    holder = updated
    for step in parents:
        child = holder.get(step)
        if not isinstance(child, dict):
            child = holder[step] = {}
        holder = child
    holder[leaf] = value
    return updated


def _style_of(name: str) -> str:
    last = name.split('.')[-1].lower()
    for style in ('offset', 'cursor'):
        if last in _PAGING_NAMES[style]:
            return style
    return 'page'


def _paging_of(schema: dict, args: dict, forced: str = '') -> tuple:
    """(style, argument name); style is page, offset, cursor or '' when none is found.

    A name the caller passed wins over anything the schema or the arguments suggest."""
    if forced:
        return _style_of(forced), forced
    declared = schema.get('properties') if isinstance(schema, dict) else None
    names = list(declared) if isinstance(declared, dict) else []
    by_lower = {str(name).lower(): str(name) for name in names + list(args or {})}
    for style, candidates in _PAGING_NAMES.items():
        hit = next((by_lower[c] for c in candidates if c in by_lower), None)
        if hit is not None:
            return style, hit
    return '', ''


# Which calls Naota may repeat on its own ------------------------------------------------------


def is_plain_read(ent: dict, args: dict) -> bool:
    """True when Naota may run this call again BY ITSELF (paging, replaying a recipe).

    This asks more than the hub's permission class does. `mcp_catalog.classify` calls any
    undescribed tool without a write word in its name a read (`trigger_workflow`,
    `apply_migration`, `checkout`): fine for one call a model makes while the owner watches,
    wrong for a call Naota repeats unattended. So the read must also be DECLARED: the catalogue
    lists the tool or this argument value as a read, or the tool's own name says it reads (get,
    list, search, report...)."""
    connection = ent.get('conn')
    tool_name = str(ent.get('tool') or '')
    if not connection or not tool_name:
        return False
    try:
        return _declared_read(connection, tool_name, args)
    except Exception:  # noqa: BLE001 - a read that cannot be proven is refused
        return False


def _declared_read(connection: dict, tool_name: str, args: dict) -> bool:
    import mcp_catalog

    connector = mcp_catalog.get(connection.get('connector_id')) or {}
    if mcp_catalog.classify(connector, tool_name, args) != 'read':
        return False
    read_patterns = (connector.get('tool_meta') or {}).get('read') or []
    lowered = tool_name.lower()
    if any(fnmatch(lowered, str(pattern).lower()) for pattern in read_patterns):
        return True
    selector = (connector.get('arg_rules') or {}).get('param')
    if selector and isinstance(args, dict) and args.get(selector) is not None:
        # classify() said read, and only the declared read values of this argument can say so
        return True
    if mcp_catalog.call_rule(connector, tool_name) is not None:
        # a gateway tool: classify() already judged the sub-action against its rules
        return True
    return bool(_READ_VERB.search(tool_name))


# Reading a source page by page ----------------------------------------------------------------


@dataclass
class _Walk:
    """What a page walk gathered."""

    rows: list = field(default_factory=list)
    first_text: str = ''
    pages_used: int = 0
    reported_total: Optional[int] = None
    complete: bool = False
    note: str = ''


def _following_call(
    style: str, param: str, call_args: dict, info: dict, page_rows: int, gathered: int
) -> tuple:
    """(arguments for the next page or None, whether the source said it has no more)."""
    no_more = info.get('has_more') is False
    if style == 'page':
        number = _read_dotted(call_args, param)
        if number is None:
            # the first call left the argument out, so the source tells where it is
            reported = info.get('page')
            number = reported if _is_count(reported) else 1
        number = _as_int(number, 1)  # a zero-based source really has a page 0
        last_page = info.get('total_pages')
        if (_is_count(last_page) and number >= last_page) or no_more:
            return None, True  # checked again against the reported total afterwards
        return _with_dotted(call_args, param, number + 1), False
    if style == 'offset':
        total = info.get('total')
        if (_is_count(total) and gathered >= total) or no_more:
            return None, True
        start = _as_int(_read_dotted(call_args, param) or 0, 0)
        return _with_dotted(call_args, param, start + page_rows), False
    if style == 'cursor':
        marker = info.get('next_cursor')
        if not marker or no_more:
            return None, True
        return _with_dotted(call_args, param, marker), False
    return None, False


def _size_estimate(rows: list) -> int:
    """Characters of a page, judged from its first five rows."""
    sample = rows[:5]
    sampled = sum(len(json.dumps(row, ensure_ascii=False, default=str)) for row in sample)
    return sampled * max(1, len(rows)) // max(1, len(sample))


def _fingerprint(rows: list) -> str:
    head = json.dumps(rows[:3], sort_keys=True, default=str)
    return hashlib.sha256(head.encode()).hexdigest()


async def _walk_pages(
    entry: dict, name: str, call_args: dict, pages: int, style: str, param: str, pointer
) -> tuple:
    """Reads up to `pages` pages. Returns (error text of a failed first call or '', _Walk)."""
    import mcp_client

    walk = _Walk()
    began = time.time()
    previous = ''
    size = 0
    for index in range(pages):
        with shaper.raw_results():
            text = str(await mcp_client.call_route({name: entry}, name, call_args))
        if text.lstrip().startswith('ERROR:'):
            if not index:
                return text, walk
            walk.note = 'stopped early: ' + text.strip()[:300]
            break
        if not index:
            walk.first_text = text
        page, envelope, pointer = await asyncio.to_thread(query.records_of_page, text, pointer)
        info = query.page_info(envelope)  # markers of this page only, never the page before
        if _is_count(info.get('total')):
            walk.reported_total = info['total']
        if not page:
            # an empty later page ends the list; an empty first one is not a record list at all
            walk.complete = bool(index)
            break
        fingerprint = _fingerprint(page)
        if fingerprint == previous:
            walk.note = (
                f'the tool returned the same page again: `{param}` is not its paging argument'
            )
            break
        previous = fingerprint
        walk.pages_used += 1
        # Empty fields go: a third of a real record is nulls, and a month of pages must fit in memory.
        page = await asyncio.to_thread(shaper.lean_copy, page, True)
        walk.rows.extend(page)
        size += _size_estimate(page)
        if len(walk.rows) >= _DATASET_ROW_CAP or size >= _DATASET_CHAR_CAP:
            walk.note = 'stopped at the dataset size limit'
            break
        if time.time() - began > _WALK_SECONDS:
            walk.note = 'stopped at the time limit'
            break
        following, finished = _following_call(
            style, param, call_args, info, len(page), len(walk.rows)
        )
        if following is None:
            if finished:
                walk.complete = True
            elif pages > 1:
                walk.note = (
                    "only one page read: no paging argument was found in the tool's schema. Pass `page_param` "
                    'with its name'
                )
            break
        call_args = following
    return '', walk


def _refusal(name: str, entry: Optional[dict], args: dict) -> str:
    if not entry or name == TOOL:
        return _failure(
            f"no tool named '{name}'. Use the exact name from the tool list or the tool search."
        )
    if not is_plain_read(entry, args):
        return _failure(
            f"'{name}' is not a tool {TOOL} may call by itself: it must be a connection tool that is clearly "
            'a read. Call the tool directly; if its answer is large, the notice gives a ref to use here.'
        )
    return ''


def _dataset_meta(name: str, walk: _Walk, pages: int) -> dict:
    """The dataset's meta. The source's own count has the last word: fewer records than it reports
    is never complete."""
    count = len(walk.rows)
    total = walk.reported_total
    counted = _is_count(total)
    short = counted and count < total
    reason = walk.note
    if short and walk.complete and not reason:
        reason = f'read {count} of the {total} records the source reports'
    complete = not short if counted else walk.complete
    meta = dict(
        source_tool=name,
        pages_read=walk.pages_used,
        records=count,
        complete=bool(complete),
        fetched_at=int(time.time()),
    )
    if counted:
        meta['reported_total'] = total
    if reason:
        meta['note'] = reason
    elif not complete and walk.pages_used >= pages > 0:
        meta['note'] = (
            f'read {walk.pages_used} page(s) as asked; more may exist. Pass a larger `pages` to read on'
        )
    return meta


async def _gather(
    route: dict,
    specs: dict,
    name: str,
    args: dict,
    *,
    pages: int = 1,
    page_param: str = '',
    path: str = '',
    scope: str = '',
) -> tuple:
    """Reads a read-only tool into one stored dataset. Returns (error, loaded, ref, meta)."""
    entry = route.get(name)
    refused = _refusal(name, entry, args)
    if refused:
        return refused, None, '', {}
    pages = max(1, min(_page_cap(), int(pages or 1)))
    schema = (specs.get(name) or {}).get('schema') or {}
    style, param = _paging_of(schema, args, page_param)
    first_args = json.loads(json.dumps(args or {}))
    error, walk = await _walk_pages(entry, name, first_args, pages, style, param, path or None)
    if error:
        return error, None, '', {}
    if not walk.rows:
        # one answer with no record list (a report object, a page of text): an ordinary stored result
        loaded = await asyncio.to_thread(query.load, walk.first_text, None)
        stored_kind = 'text' if loaded['kind'] == 'text' else 'json'
        ref = await asyncio.to_thread(
            store.put,
            walk.first_text,
            scope=scope,
            tool=name,
            conn_id=_conn_id(entry),
            kind=stored_kind,
        )
        return '', loaded, ref, {'source_tool': name, 'pages_read': 1}
    meta = _dataset_meta(name, walk, pages)
    body = await asyncio.to_thread(query.make_dataset, walk.rows, meta)
    ref = await asyncio.to_thread(
        store.put,
        body,
        scope=scope,
        tool=name,
        conn_id=_conn_id(entry),
        kind='dataset',
        meta=meta,
    )
    loaded = dict(kind='records', records=walk.rows, pointer='/records', data=None, meta=meta)
    return '', loaded, ref, meta


# Answering from what was loaded ---------------------------------------------------------------


def _text_answer(loaded: dict, ref: str, args: dict, max_chars: int) -> str:
    if args.get('sql') or args.get('fields'):
        raise query.QueryError(
            'this result is plain text, not records: use `search` or `offset`/`limit` (lines).'
        )
    return query.text_view(
        loaded['text'],
        ref,
        search=str(args.get('search') or ''),
        offset=args.get('offset') or 0,
        limit=args.get('limit') or 80,
        max_chars=max_chars,
    )


# (depth, longest text) pairs tried in turn until the outline fits.
_OUTLINE_STEPS = ((6, 2000), (4, 600), (3, 200), (2, 120), (1, 80))


def _document_answer(loaded: dict, ref: str, args: dict, max_chars: int) -> str:
    if args.get('sql'):
        raise query.QueryError(
            'this result has no list of records to query. Pass `path` to a list inside it, '
            'or read it without `sql`.'
        )
    rendered = ''
    for depth, text_max in _OUTLINE_STEPS:
        label = 'document' if depth == 6 else 'outline'
        shape = shaper.outline(shaper.lean_copy(loaded['data'], True), 0, depth, text_max)
        rendered = json.dumps(
            {'naota_query': {'ref': ref, 'shown_as': label}, 'document': shape},
            ensure_ascii=False,
            separators=(',', ':'),
            default=str,
        )
        if len(rendered) <= max_chars:
            return rendered
    return rendered[:max_chars]


def _records_answer(loaded: dict, ref: str, args: dict, max_chars: int, scope: str) -> str:
    # The next question about the same stored result reuses its database. The scope is part of
    # the key because a ref belongs to one brain.
    cache_key = f'{store.norm_scope(scope)}|{ref}|{loaded.get("pointer")}' if ref else ''
    if args.get('sql'):
        return query.run_sql(loaded, ref, args['sql'], max_chars=max_chars, cache_key=cache_key)
    if args.get('describe'):
        return query.schema_view(loaded, ref, max_chars=max_chars, cache_key=cache_key)
    return query.slice_records(
        loaded,
        ref,
        fields=args.get('fields'),
        offset=args.get('offset') or 0,
        limit=args.get('limit') or 50,
        max_chars=max_chars,
    )


def _answer(loaded: dict, ref: str, args: dict, source: Optional[dict], scope: str = '') -> str:
    max_chars = query.clamp_chars(args.get('max_chars'))
    if loaded['kind'] == 'text':
        return _text_answer(loaded, ref, args, max_chars)
    if loaded['kind'] == 'document':
        return _document_answer(loaded, ref, args, max_chars)
    reply = _records_answer(loaded, ref, args, max_chars, scope)
    if not source:
        return reply
    parsed = json.loads(reply)
    parsed['naota_query']['source'] = source
    return json.dumps(parsed, ensure_ascii=False, separators=(',', ':'), default=str)


# The tool itself ------------------------------------------------------------------------------


def _tool_args(raw) -> dict:
    """The `args` of a source call; a JSON string is accepted, anything unreadable becomes {}."""
    if isinstance(raw, str):
        with contextlib.suppress(ValueError):
            raw = json.loads(raw)
    return raw if isinstance(raw, dict) else {}


async def _note_answer(name: str, args: dict, ref: str, answer: str) -> None:
    """Feeds the hub's meter and, inside a recurring job, its read chain (job_recipes.py) records
    this call like any other read."""
    import mcp_hub

    await asyncio.to_thread(mcp_hub.note_query_answer, name or TOOL, len(answer))
    import job_recipes
    import turn_context

    job = str((turn_context.current() or {}).get('job') or '')
    if job and shaper.audience() == 'model':
        job_recipes.note_call(job, TOOL, args, ok=True, ref=ref)


def build(route_ref: dict, specs_ref: dict, scope: str) -> tuple:
    """(tool spec, route entry) of naota_query for one discovered tool list.

    The hub fills `route_ref` and `specs_ref` only AFTER every other tool is in place, so this
    closure always dispatches through the final guarded routes."""

    async def from_stored(ref: str, args: dict) -> tuple:
        stored = await asyncio.to_thread(store.get, ref, scope)
        if not stored:
            return _unknown_ref(ref), None, ref, None
        loaded = await asyncio.to_thread(query.load, stored['text'], args.get('path') or None)
        has_meta = stored.get('kind') == 'dataset' and loaded.get('meta')
        return '', loaded, ref, (_picked(loaded['meta']) if has_meta else None)

    async def from_tool(name: str, args: dict) -> tuple:
        error, loaded, stored_ref, meta = await _gather(
            route_ref,
            specs_ref,
            name,
            _tool_args(args.get('args')),
            pages=args.get('pages') or 1,
            page_param=str(args.get('page_param') or ''),
            path=str(args.get('path') or ''),
            scope=scope,
        )
        if error:
            return error, None, '', None
        source = _picked(meta)
        if not stored_ref:
            source['ref_unavailable'] = (
                'this dataset could not be stored; repeat `tool`+`args` to query again'
            )
        return '', loaded, stored_ref, source

    async def run_query(raw_args):
        args = raw_args if isinstance(raw_args, dict) else {}
        ref = str(args.get('ref') or '').strip()
        name = str(args.get('tool') or '').strip()
        if not ref and not name:
            return _failure(
                'pass `ref` (a stored result) or `tool`+`args` (a read-only connection tool).'
            )
        try:
            loading = from_stored(ref, args) if ref else from_tool(name, args)
            problem, loaded, ref, source = await loading
            if problem:
                return problem
            loop = asyncio.get_running_loop()
            reply = await loop.run_in_executor(
                _SQL_WORKERS, _answer, loaded, ref, args, source, scope
            )
            # metering and recording never cost the answer
            with contextlib.suppress(Exception):
                await _note_answer(name, args, ref, reply)
            return reply
        except query.QueryError as exc:
            return _failure(str(exc))
        except Exception as exc:  # noqa: BLE001 - a tool answers instead of raising
            return _failure(f'{TOOL} failed: {type(exc).__name__}: {exc}')

    spec = dict(
        fn=TOOL,
        server='naota',
        name=TOOL,
        namespace='naota',
        description=DESCRIPTION,
        schema=SCHEMA,
    )
    entry = dict(
        call=run_query,
        hat_nhan=True,
        source_type='builtin',
        source_id='naota',
        effect='read',
        required_mode='readonly',
        health='healthy',
    )
    return spec, entry
