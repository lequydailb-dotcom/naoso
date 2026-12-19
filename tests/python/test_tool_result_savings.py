"""Old behaviour against new, on data shaped like a real install: smaller, and still correct?

    python tests/run.py tool_result_savings -v     (prints the table)

The fake shop orders mirror a real measurement from 2026-11-10: roughly 107 fields per order, a
third of them empty, nested line items and a status history, and a page of ten runs 75,000 to
180,000 characters once pretty-printed. Three jobs are measured, the old way (an API engine kept
the head and tail of the first 8,000 characters) and the new way.

Shrinking the result means nothing if the number comes out wrong, so each job checks the answer.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import random
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-savings-'))

import config  # noqa: E402
import engine  # noqa: E402
import mcp_catalog  # noqa: E402
import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402
import tool_result_shaper as shaper  # noqa: E402

failed = []


def check(label, passed, info=None):
    note = '' if passed or info is None else f'  [{info}]'
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed.append(label)


random.seed(20261110)
STATUSES = ['new', 'confirmed', 'shipped', 'delivered', 'returned', 'cancelled']
PAGE_SIZE = 10
CONNECTOR = 'savings-test-pos'
POS_URL = 'https://pos.test/mcp'


def line_item(i, j):
    # random is drawn in a fixed order (quantity, then price) so the data never shifts
    quantity = random.randint(1, 4)
    price = random.choice([85000, 120000, 240000])
    return {
        'id': i * 10 + j,
        'product_id': 500 + j,
        'variation_id': 9000 + j,
        'name': f'Nước mắm cốt loại {j}',
        'quantity': quantity,
        'retail_price': price,
        'discount_each_product': 0,
        'is_bonus_product': False,
        'note': None,
        'weight': 500,
        'images': [f'https://cdn.example/img/{j}-{k}.jpg' for k in range(3)],
        'fields': None,
        'variation_info': {
            'sku': f'NM-{j}',
            **dict.fromkeys(['barcode', 'color', 'size', 'detail']),
        },
    }


def history_entry(day, k):
    return {
        'updated_at': f'{day}T{9 + k}:00:00',
        'editor_id': 'u1',
        'editor': None,
        'status': {'old': STATUSES[k % 6], 'new': STATUSES[(k + 1) % 6]},
        'note': {'old': None, 'new': None},
        'extra': None,
    }


def order(i):
    items = [line_item(i, j) for j in range(random.randint(1, 4))]
    total = sum(item['quantity'] * item['retail_price'] for item in items)
    day = f'2026-10-{1 + i % 31:02d}'
    name, phone = f'Khách hàng {i}', f'09{10000000 + i}'
    street = f'{i} Đường số 5, Phường Tân Phong'
    status = random.choice(STATUSES)
    customer = {'id': f'c{i}', 'name': name, 'phone_number': phone}
    customer.update(dict.fromkeys(['fb_id', 'email', 'gender', 'date_of_birth']))
    customer.update(tags=[], level=None, order_count=random.randint(1, 9))
    customer.update(succeed_order_count=1, returned_order_count=0)
    pickup = {'status': 'picked', 'location': 'Kho Q7', 'updated_at': '2026-10-02T08:00:00'}
    pickup['note'] = None
    result = {
        'id': 700000 + i,
        'system_id': 4200 + i,
        'shop_id': 7,
        'status': status,
        'status_name': 'x',
        'inserted_at': f'{day}T{8 + i % 12:02d}:15:00',
        'updated_at': f'{day}T18:00:00',
        'total_price': total,
        'cod': total,
        'shipping_fee': 25000,
        'customer': customer,
        'shipping_address': {
            'full_name': name,
            'phone_number': phone,
            'address': street,
            'province_id': '79',
            'district_id': '778',
            'commune_id': '27478',
            'full_address': street + ', Quận 7, Hồ Chí Minh',
            'post_code': None,
            'country_code': '84',
        },
        'items': items,
        'tags': [],
        **dict.fromkeys(['note', 'note_print']),
        'page_id': '1234567890',
        'ads_source': None,
        'histories': [history_entry(day, k) for k in range(5)],
        'partner': {
            'partner_id': 3,
            'extend_code': f'GHN{i}',
            'is_returned': None,
            'cod': total,
            'total_fee': 25000,
            **dict.fromkeys(['delivery_name', 'delivery_tel', 'updated_at']),
            'extend_update': [pickup] * 3,
        },
        'warehouse_info': {
            'name': 'Kho chính',
            'phone_number': '0900000000',
            'address': 'Quận 7',
            'province_id': '79',
        },
    }
    # a real order drags along about seventy mostly empty fields
    for k in range(70):
        if k % 3:
            filler = None
        else:
            filler = f'value-{k}' if k % 2 else 0
        result[f'extra_field_{k}'] = filler
    return result


ORDERS = [order(i) for i in range(300)]
TRUE_REVENUE = sum(o['total_price'] for o in ORDERS)
TRUE_BY_STATUS = {}
for o in ORDERS:
    TRUE_BY_STATUS[o['status']] = TRUE_BY_STATUS.get(o['status'], 0) + 1


def one_page(n):
    return ORDERS[(n - 1) * PAGE_SIZE : n * PAGE_SIZE]


def page_text(n):
    envelope = {
        'data': one_page(n),
        'success': True,
        'page_number': n,
        'page_size': PAGE_SIZE,
        'total_pages': len(ORDERS) // PAGE_SIZE,
        'total_entries': len(ORDERS),
    }
    return 'HTTP 200 OK\n---\n' + json.dumps(envelope, indent=2, ensure_ascii=False)


pos_calls = []


class FakePool:
    async def call_tool(self, spec, tool, args):
        args = dict(args or {})
        pos_calls.append(args)
        return page_text(int(args.get('page_number') or 1))


CONN = {
    'id': 'pos1',
    'connector_id': CONNECTOR,
    'label': 'POS',
    'slug': 'pos',
    'namespace': 'pos',
    'perm': 'readonly',
    'deny_tools': [],
}
catalog_get = mcp_catalog.get


def fake_catalog_get(cid):
    if cid != CONNECTOR:
        return catalog_get(cid)
    return {'id': cid, 'name': 'POS', 'tool_meta': {'read': ['list_*']}}


async def fake_discover(conns, bo_qua=None):
    fn = 'pos__list_orders'
    tool = {
        'fn': fn,
        'server': 'pos',
        'name': 'list_orders',
        'description': 'list orders',
        'schema': {'type': 'object', 'properties': {'page_number': {'type': 'integer'}}},
        'conn_id': 'pos1',
        'connector_id': CONNECTOR,
        'namespace': 'pos',
        'label': 'POS',
    }
    spec = {'transport': 'http', 'url': POS_URL, 'headers': {}}
    return [tool], {fn: {'spec': spec, 'tool': 'list_orders', 'conn': dict(CONN)}}


mcp_catalog.get = fake_catalog_get
mcp_store.resolved = lambda enabled_only=True: [
    dict(CONN, transport='http', url=POS_URL, headers={}, env={})
]
mcp_client.discover_resolved = fake_discover
mcp_client.pool = FakePool()
mcp_hub._builtin_tools = lambda *a, **k: ([], {})
config.read_settings = lambda: {'mcp': {'lazy_tools': 'off'}}
shaper.settings(force=True)
BRAIN = tempfile.mkdtemp(prefix='savings-brain-')
tools, route = asyncio.run(
    mcp_hub.discover_all('full', vault_root=BRAIN, include_plugins=False, force_refresh=True)
)


def ask(fn, args):
    return asyncio.run(engine._call_tool_for_model(route, fn, args))


def visible_orders(text, page=1):
    """Orders of `page` whose own id shows up in `text`, i.e. ones a reader could even name."""
    return sum(f'"id": {o["id"]}' in text or f'"id":{o["id"]}' in text for o in one_page(page))


table_rows = []
raw = page_text(1)
check(
    'one fixture page weighs what a real one does (ten orders, tens of thousands of chars)',
    60_000 <= len(raw) <= 220_000,
    len(raw),
)

# === job 1: the ten most recent orders
old_cut = engine._clip_tool_result(raw, ten='pos__list_orders')
first = ask('pos__list_orders', {})
stored = json.loads(first)['naota_stored_result']
picked = ask(
    'naota_query',
    {'ref': stored['ref'], 'fields': ['id', 'status', 'total_price', 'customer.name']},
)
seen = visible_orders(old_cut)
check('old way: the cut left at most one of the ten orders readable', seen <= 1, seen)
records = json.loads(picked)['records']
check(
    'new way: all ten orders with the requested fields and exact values',
    [(r['id'], r['total_price']) for r in records]
    == [(o['id'], o['total_price']) for o in ORDERS[:PAGE_SIZE]],
)
check(
    'new way: the first reply lists the non-empty fields the model can ask for',
    {'id', 'status', 'total_price', 'customer', 'items'} <= set(stored['fields']),
)
job1_cost = len(first) + len(picked)
table_rows.append(
    (
        'ten latest orders',
        len(raw),
        len(old_cut),
        job1_cost,
        f'{seen} of 10 visible',
        '10 of 10, exact',
    )
)
check(
    'job 1 is cheaper than the old cut and under a tenth of the raw text',
    job1_cost <= len(old_cut) and job1_cost < len(raw) * 0.1,
    (len(first), len(picked)),
)

# === job 2: this month's revenue split by status, 300 orders over 30 pages
pos_calls.clear()
month_query = {
    'tool': 'pos__list_orders',
    'args': {},
    'pages': 100,
    'sql': 'SELECT status, COUNT(*), SUM(total_price) FROM records GROUP BY status ORDER BY status',
}
answer = ask('naota_query', month_query)
doc = json.loads(answer)
check(
    'new way: code read all thirty pages, the model read none',
    len(pos_calls) == 30 and doc['naota_query']['source']['complete'] is True,
)
check(
    'new way: order count per status matches exactly',
    {row[0]: row[1] for row in doc['rows']} == TRUE_BY_STATUS,
    doc['rows'],
)
check('new way: total revenue matches exactly', sum(row[2] for row in doc['rows']) == TRUE_REVENUE)
pages = range(1, 31)
raw_month = sum(len(page_text(n)) for n in pages)
old_month = 30 * len(old_cut)
seen_month = sum(visible_orders(engine._clip_tool_result(page_text(n)), n) for n in pages)
check(
    'old way: thirty cut pages exposed one order in ten at best, so no total could be made',
    seen_month <= 30,
    seen_month,
)
table_rows.append(
    (
        'month by status, 300 orders',
        raw_month,
        old_month,
        len(answer),
        f'{seen_month} of 300 visible',
        '300 of 300, exact',
    )
)
check(
    'job 2 hands the conversation less than 1% of the old cut',
    len(answer) < old_month * 0.01,
    (len(answer), old_month),
)

top_sql = 'SELECT i.name, SUM(i.quantity) q FROM records_items i GROUP BY 1 ORDER BY q DESC LIMIT 3'
follow = ask('naota_query', {'ref': doc['naota_query']['ref'], 'sql': top_sql})
sold = {}
for o in ORDERS:
    for item in o['items']:
        sold[item['name']] = sold.get(item['name'], 0) + item['quantity']
best_three = sorted(sold.items(), key=lambda pair: -pair[1])[:3]
calls_so_far = len(pos_calls)
follow_rows = json.loads(follow)['rows']
check(
    'a follow-up (best sellers) works on the same dataset and is exact',
    [tuple(row) for row in follow_rows] == best_three and len(pos_calls) == calls_so_far,
    follow_rows,
)


# === job 3: a mid-size result CLI engines used to swallow whole (31 days of figures)
def day_figures(d):
    return {'revenue': d * 1000, 'orders': d, 'aov': 1000, **{f'm{k}': d * k for k in range(11)}}


days = range(1, 32)
month_revenue = sum(d * 1000 for d in days)
report = json.dumps(
    {
        'data': [
            {'time': f'2026-10-{d:02d}', 'result': day_figures(d), 'success': day_figures(d)}
            for d in days
        ],
        'summary': {'revenue': month_revenue, 'orders': sum(days)},
        'pagination': None,
    },
    indent=2,
)
with shaper.for_model():
    shaped = shaper.shape(report, scope=BRAIN)
check(
    'the 31-day report comes back as one table holding every day plus the period summary',
    shaped.kind == 'table'
    and all(f'2026-10-{d:02d}' in shaped.text for d in days)
    and str(month_revenue) in shaped.text,
    shaped.kind,
)
grid = json.loads(shaped.text)['result']['data']
day17 = dict(zip(grid['columns'], grid['rows'][16]))
check(
    'the table is faithful: day 17 gives back its own numbers',
    (day17['time'], day17['result.revenue'], day17['success.m10']) == ('2026-10-17', 17000, 170),
    day17,
)
table_rows.append(
    (
        '31-day report (CLI engines took it whole)',
        len(report),
        len(report),
        shaped.sent_chars,
        '31 of 31 days',
        '31 of 31 days, as a table',
    )
)
check(
    'job 3 sends at most 45% of what a CLI engine used to get',
    shaped.sent_chars <= len(report) * 0.45,
    (shaped.sent_chars, len(report)),
)

layout = '%-44s %12s %12s %10s   %-20s %s'
print('\n' + layout % ('job', 'raw chars', 'before', 'after', 'before: data', 'after: data'))
for job, raw_n, old_n, new_n, old_data, new_data in table_rows:
    print(layout % (job, f'{raw_n:,}', f'{old_n:,}', f'{new_n:,}', old_data, new_data))
stats = mcp_hub.result_size_stats(days=1)
print(
    f'\nsizes log: {stats["calls"]} calls, {stats["raw_chars"]:,} raw chars, '
    f'{stats["sent_chars"]:,} handed to a model, '
    f'saved {stats["saved_pct"]}% (about {stats["saved_tokens_est"]:,} tokens)'
)
check(
    'the size meter of the install also shows almost nothing was handed over',
    stats['saved_pct'] > 95,
    stats['saved_pct'],
)

if failed:
    raise SystemExit(f'{len(failed)} FAIL: ' + '; '.join(failed))
print('All green')
