"""Does the result layer keep up as the data, the store and the traffic grow?

    python tests/run.py tool_result_scale -v     (prints the measurements)

Everything here is measured rather than assumed. Each case prints its numbers and checks a
ceiling loose enough for a slow CI machine yet tight enough to catch a change that makes the
cost scale with the wrong thing:

  1. single results of 150 KB, 1.3 MB and 6.4 MB: shaping time follows the size, the view does not;
  2. a store filled far past its ceiling: writes stay fast and the oldest copies are evicted;
  3. a dataset near the size limit (40,000 records): load, a grouped SQL query, a follow-up;
  4. 200 pages read by naota_query in a single call;
  5. 24 large results at once: the event loop keeps responding while they are parsed and stored;
  6. a tool search across 600 tools.
"""

from _paths import SERVER  # noqa: E402,F401
import asyncio
import json
import os
import random
import tempfile
import time
import tracemalloc

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-scale-'))

import config  # noqa: E402
import engine  # noqa: E402
import mcp_catalog  # noqa: E402
import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402
import tool_result_query as query  # noqa: E402
import tool_result_shaper as shaper  # noqa: E402
import tool_result_store as store  # noqa: E402

STATUSES = ('new', 'done', 'returned', 'cancelled')
SCOPE = '/scale'
SQL_BY_STATUS = 'SELECT status, COUNT(*), SUM(total) FROM records GROUP BY status ORDER BY status'
SQL_COUNT = 'SELECT COUNT(*) FROM records'
SQL_DONE_BY_SKU = (
    'SELECT i.sku, SUM(i.qty * i.price) FROM records_items i JOIN records r '
    "ON r._row = i._record WHERE r.status = 'done' GROUP BY i.sku ORDER BY 2 DESC"
)

failures = []
random.seed(11)


def check(name, cond, extra=None):
    detail = '' if cond or extra is None else f'  [{extra}]'
    print(('ok   ' if cond else 'FAIL ') + name + detail)
    if not cond:
        failures.append(name)


def fake_order(i, pad=40):
    """An order shaped like a real POS reply, including a pile of empty fields."""
    line_items = [
        {'sku': f'SP{j}', 'qty': 1 + (i + j) % 3, 'price': 50000 * (j + 1)}
        for j in range(1 + i % 3)
    ]
    return {
        'id': i,
        'status': STATUSES[i % 4],
        'total': (i % 97) * 1000,
        'created_at': f'2026-{1 + i % 12:02d}-{1 + i % 28:02d}T10:00:00',
        'note': None,
        'tags': [],
        'customer': {
            'name': f'Khách {i}',
            'phone': f'09{10000000 + i}',
            'city': ('HN', 'HCM', 'DN')[i % 3],
        },
        'items': line_items,
        'pad': 'x' * pad,
        **{f'e{k}': None for k in range(20)},
    }


def orders_reply(count, pad=40):
    body = {
        'data': [fake_order(i, pad) for i in range(count)],
        'total_entries': count,
        'page_number': 1,
    }
    return json.dumps(body, indent=2)


def totals_by_status(count):
    totals = {}
    for i in range(count):
        status = STATUSES[i % 4]
        totals[status] = totals.get(status, 0) + (i % 97) * 1000
    return totals


def timed(fn, *args, **kwargs):
    started = time.time()
    result = fn(*args, **kwargs)
    return result, time.time() - started


def peak_memory(fn, *args, **kwargs):
    tracemalloc.start()
    fn(*args, **kwargs)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    return peak


def shape_for_model(raw):
    with shaper.for_model():
        return shaper.shape(raw, scope=SCOPE)


config.read_settings = lambda: {'mcp': {'lazy_tools': 'off'}}
shaper.settings(force=True)
store.configure(os.path.join(os.environ['NAOTA_STATE_DIR'], 'scale.sqlite3'))


# ------------------------------------------------------------------
# 1. A single result, growing
# ------------------------------------------------------------------
def check_single_result_growth():
    print('\n-- one result --')
    view_sizes = []
    durations = []
    # Warm-up: the first use loads the encryption key.
    shape_for_model(orders_reply(20))
    for label, count in (('150 KB', 170), ('1.3 MB', 1400), ('6.4 MB', 7000)):
        raw = orders_reply(count)
        # Timed without the memory tracer, which slows Python down about 3x.
        shaped, seconds = timed(shape_for_model, raw)
        peak = peak_memory(shape_for_model, raw)
        view_sizes.append(shaped.sent_chars)
        durations.append((len(raw), seconds))
        print(
            f'   {label:>7}: raw {len(raw):>10,} chars -> view {shaped.sent_chars:,} chars ({shaped.kind}) '
            f'in {seconds * 1000:6.0f} ms, peak memory {peak / len(raw):.1f}x the result'
        )
        check(
            f'{label}: the view stays under the inline cap whatever the size',
            shaped.sent_chars <= shaper.INLINE_MAX_DEFAULT and shaped.ref,
        )
        check(
            f"{label}: shaping uses a bounded multiple of the result's own size in memory",
            peak < len(raw) * 14,
            peak / len(raw),
        )
    check(
        'the view does not grow with the result',
        max(view_sizes) - min(view_sizes) < 2500,
        view_sizes,
    )
    seconds_per_mb = [seconds / (size / 1e6) for size, seconds in durations]
    check(
        'shaping time grows in step with the size, not faster',
        seconds_per_mb[2] < seconds_per_mb[0] * 4 + 0.2 and durations[2][1] < 6,
        seconds_per_mb,
    )


# ------------------------------------------------------------------
# 2. A store pushed far over its ceiling
# ------------------------------------------------------------------
def check_store_over_ceiling():
    print('\n-- store --')
    os.environ['NAOTA_TOOL_RESULT_STORE_MB'] = '16'
    # Random characters so compression cannot shrink it.
    incompressible = ''.join(
        random.choice('abcdefghijklmnopqrstuvwxyz0123456789 ') for _ in range(400_000)
    )
    started = time.time()
    # About 60 MB raw in all.
    refs = [store.put(incompressible + str(i), scope=SCOPE) for i in range(150)]
    write_ms = (time.time() - started) * 1000 / len(refs)
    store.sweep()
    stats = store.stats()
    started = time.time()
    for ref in refs[-20:]:
        assert store.get(ref, SCOPE) is not None
    read_ms = (time.time() - started) * 1000 / 20
    print(
        f'   150 results of 400 KB: {write_ms:.1f} ms per write, {read_ms:.1f} ms per read, '
        f'{stats["items"]} kept in {stats["stored_bytes"] / 1e6:.1f} MB (ceiling 16 MB)'
    )
    check('the store never passes its ceiling', stats['stored_bytes'] <= 16 * 1024 * 1024, stats)
    check(
        'the newest copies are the ones kept',
        store.get(refs[-1], SCOPE) is not None and store.get(refs[0], SCOPE) is None,
    )
    check('a write stays quick however full the store is', write_ms < 400, write_ms)
    check('a read stays quick', read_ms < 200, read_ms)
    os.environ.pop('NAOTA_TOOL_RESULT_STORE_MB')


# ------------------------------------------------------------------
# 3. A dataset at the size limit
# ------------------------------------------------------------------
def check_dataset_at_limit():
    print('\n-- query --')
    record_count = 40_000
    records = [shaper.lean_copy(fake_order(i, 150), True) for i in range(record_count)]
    body = query.make_dataset(records, {'source_tool': 't'})
    loaded, load_s = timed(query.load, body)
    grouped_text, sql_s = timed(query.run_sql, loaded, 'tr_x', SQL_BY_STATUS)
    grouped = json.loads(grouped_text)
    peak = peak_memory(query.run_sql, loaded, 'tr_x', SQL_COUNT)
    join_text, join_s = timed(query.run_sql, loaded, 'tr_x', SQL_DONE_BY_SKU)
    joined = json.loads(join_text)
    expected = totals_by_status(record_count)
    line_item_count = sum(1 + i % 3 for i in range(record_count))
    print(
        f'   {record_count:,} records, {len(body) / 1e6:.1f} MB: parse {load_s:.2f} s, grouped query {sql_s:.2f} s, '
        f'join over {line_item_count:,} line items {join_s:.2f} s, peak memory {peak / 1e6:.0f} MB'
    )
    check(
        'totals over 40,000 records are exact',
        {row[0]: row[2] for row in grouped['rows']} == expected,
    )

    # A second question on the same stored result reuses its database.
    query.clear_database_cache()
    _, first_s = timed(query.run_sql, loaded, 'tr_x', SQL_COUNT, cache_key='scale|tr_x')
    again_text, next_s = timed(
        query.run_sql,
        loaded,
        'tr_x',
        'SELECT status, SUM(total) FROM records GROUP BY 1 ORDER BY 1',
        cache_key='scale|tr_x',
    )
    again = json.loads(again_text)
    print(
        f'   first question {first_s:.2f} s (loads the records), the next one {next_s * 1000:.0f} ms (same database)'
    )
    check(
        'a follow-up question does not load the records again',
        next_s < first_s / 4 and next_s < 1.0,
        (first_s, next_s),
    )
    check('...and is just as exact', {row[0]: row[1] for row in again['rows']} == expected)

    # Other results come and go; the cache must stay small.
    small_dataset = {'kind': 'records', 'pointer': '/', 'records': [{'a': j} for j in range(1500)]}
    for i in range(4):
        query.run_sql(small_dataset, f'tr_{i}', SQL_COUNT, cache_key=f'scale|tr_{i}')
    check(
        'the database cache is bounded',
        len(query._db_cache) <= query.DB_CACHE_ITEMS,
        len(query._db_cache),
    )
    query.clear_database_cache()

    check(
        'the join over line items answers',
        len(joined['rows']) == 3 and joined['rows'][0][1] > 0,
        joined['rows'],
    )
    check(
        'a dataset at the limit is queried in seconds, not minutes',
        load_s + sql_s < 30 and join_s < 30,
        (load_s, sql_s, join_s),
    )
    check(
        'memory for the query stays within a few times the dataset',
        peak < len(body) * 8,
        peak / len(body),
    )


check_single_result_growth()
check_store_over_ceiling()
check_dataset_at_limit()

# ------------------------------------------------------------------
# 4 and 5. Through the hub: 200 pages in one call, 24 large results at once
# ------------------------------------------------------------------
print('\n-- hub --')
ORDER_PAGES = {
    page: json.dumps(
        {
            'data': [fake_order((page - 1) * 10 + i, 2500) for i in range(10)],
            'page_number': page,
            'total_pages': 200,
            'total_entries': 2000,
        },
        indent=2,
    )
    for page in range(1, 201)
}
LARGE_REPLY = orders_reply(150, 400)
source_call_count = [0]

POS_CONN = {
    'id': 'pos1',
    'connector_id': 'scale-test-pos',
    'label': 'POS',
    'slug': 'pos',
    'namespace': 'pos',
    'perm': 'readonly',
    'deny_tools': [],
}


class PagedPosPool:
    async def call_tool(self, spec, tool, args):
        source_call_count[0] += 1
        await asyncio.sleep(0)
        if tool == 'list_orders':
            return ORDER_PAGES.get(int((args or {}).get('page_number') or 1), '{}')
        return LARGE_REPLY


async def discover_pos(conns, bo_qua=None):
    spec = {'transport': 'http', 'url': 'https://pos.test/mcp', 'headers': {}}
    tools = []
    route = {}
    for name in ('list_orders', 'get_big'):
        fn = f'pos__{name}'
        route[fn] = {'spec': spec, 'tool': name, 'conn': dict(POS_CONN)}
        tools.append(
            {
                'fn': fn,
                'server': 'pos',
                'name': name,
                'description': name,
                'schema': {'type': 'object', 'properties': {'page_number': {'type': 'integer'}}},
                'conn_id': 'pos1',
                'connector_id': POS_CONN['connector_id'],
                'namespace': 'pos',
                'label': 'POS',
            }
        )
    return tools, route


real_catalog_get = mcp_catalog.get
POS_CATALOG_ENTRY = {
    'id': 'scale-test-pos',
    'name': 'POS',
    'tool_meta': {'read': ['list_*', 'get_*']},
}
mcp_catalog.get = (
    lambda cid: POS_CATALOG_ENTRY if cid == 'scale-test-pos' else real_catalog_get(cid)
)
mcp_store.resolved = lambda enabled_only=True: [
    dict(POS_CONN, transport='http', url='https://pos.test/mcp', headers={}, env={})
]
mcp_client.discover_resolved = discover_pos
mcp_client.pool = PagedPosPool()
mcp_hub._builtin_tools = lambda *a, **k: ([], {})
BRAIN = tempfile.mkdtemp(prefix='scale-brain-')


async def watch_loop_stalls(stalls, stop_flag):
    """Tick every 5 ms and record how late each tick arrives."""
    previous = time.perf_counter()
    while not stop_flag[0]:
        await asyncio.sleep(0.005)
        now = time.perf_counter()
        stalls.append(now - previous - 0.005)
        previous = now


async def check_through_hub():
    _tools, route = await mcp_hub.discover_all(
        'full', vault_root=BRAIN, include_plugins=False, force_refresh=True
    )
    raw_page_chars = sum(len(text) for text in ORDER_PAGES.values())
    request = {
        'tool': 'pos__list_orders',
        'args': {},
        'pages': 200,
        'sql': 'SELECT COUNT(*), COUNT(DISTINCT id), SUM(total) FROM records',
    }
    started = time.time()
    answer = await engine._call_tool_for_model(route, 'naota_query', request)
    pages_s = time.time() - started
    parsed = json.loads(answer)
    print(
        f'   200 pages ({raw_page_chars / 1e6:.1f} MB raw) in one naota_query call: {pages_s:.1f} s, '
        f'{source_call_count[0]} source calls, answer {len(answer)} chars'
    )
    expected_row = [2000, 2000, sum((i % 97) * 1000 for i in range(2000))]
    check(
        '200 pages become one exact answer',
        parsed['rows'] == [expected_row] and parsed['naota_query']['source']['complete'] is True,
        parsed.get('rows'),
    )
    check(
        'the answer is a few hundred characters for megabytes read',
        len(answer) < 800 and raw_page_chars > 4_000_000,
        len(answer),
    )
    check('200 pages are gathered in well under the fetch time limit', pages_s < 120, pages_s)

    # The loop has to keep ticking while 24 results of about 200 KB are parsed, stored and shaped.
    stalls = []
    stop_flag = [False]
    watcher = asyncio.create_task(watch_loop_stalls(stalls, stop_flag))
    await asyncio.sleep(0.05)
    started = time.time()
    replies = await asyncio.gather(
        *[engine._call_tool_for_model(route, 'pos__get_big', {}) for _ in range(24)]
    )
    burst_s = time.time() - started
    stop_flag[0] = True
    await watcher
    worst_ms = max(stalls) * 1000
    print(
        f'   24 results of {len(LARGE_REPLY) / 1000:.0f} KB at once: {burst_s:.2f} s in all, '
        f'worst event-loop stall {worst_ms:.0f} ms'
    )
    refs = {json.loads(reply)['naota_stored_result']['ref'] for reply in replies}
    check('every one of the 24 got its own view and reference', len(refs) == 24)
    check(
        'the event loop is never held for long while results are shaped', worst_ms < 250, worst_ms
    )
    check('24 large results are served in a few seconds', burst_s < 30, burst_s)


asyncio.run(check_through_hub())

# ------------------------------------------------------------------
# 6. Tool search across many tools
# ------------------------------------------------------------------
print('\n-- tool search --')


def many_tools(count):
    tools = []
    for i in range(count):
        params = {f'p{k}': {'type': 'string', 'description': 'd' * 40} for k in range(8)}
        tools.append(
            {
                'fn': f'src{i % 40}__tool_{i}',
                'name': f'tool_{i}',
                'namespace': f'src{i % 40}',
                'label': f'Source {i % 40}',
                'description': f'Does thing {i} for orders, customers and reports. '
                + 'detail ' * 60,
                'schema': {'type': 'object', 'properties': params},
            }
        )
    return tools


_lazy_tools, lazy_route = mcp_hub._lazy_tools_and_route([], {}, many_tools(600), {}, 8)
search = lazy_route[mcp_hub._LAZY_SEARCH]['call']
started = time.time()
found = asyncio.run(search({'query': 'orders report tool_17'}))
search_ms = (time.time() - started) * 1000
print(f'   600 tools: search in {search_ms:.0f} ms, answer {len(found):,} chars')
check('a search over 600 tools is quick', search_ms < 1500, search_ms)
check(
    'its answer does not grow with the number of tools',
    len(found) <= mcp_hub._SEARCH_BUDGET_CHARS + 2500,
    len(found),
)

if failures:
    raise SystemExit(f'{len(failures)} FAIL: ' + '; '.join(failures))
print('\nAll green')
