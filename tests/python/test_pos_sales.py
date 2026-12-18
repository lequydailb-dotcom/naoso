"""Morning report with POS sales (radar weapon 3, part B): real POS numbers or a plain reason, never a guess.

    python tests/run.py pos_sales      (no network, no model: the POS is a fake tool)

Guarded here:
  1. Picking the tool: an order-reading tool by name (list first), never a writing one; a tool whose required fields
     Naota cannot fill is not used and is named.
  2. Arguments: the schema's date range in its own shape (date, date and time, epoch seconds), the largest page.
  3. Counting: orders on the day by their own date (with or without an offset), cancelled or returned ones left out,
     revenue from the total in any common form, a full page says "at least", undated orders without a range refuse.
  4. The report: off unless ticked; when ticked, orders and revenue against the day before; a POS that cannot be read
     is one plain line; the inbox numbers still go; the setting route and the Stats tab box; both languages.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-pos-sales-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import localefmt  # noqa: E402
import morning_report as mr  # noqa: E402
import pos_sales as ps  # noqa: E402

fails = []


def check(name, cond, more=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (('  [' + str(more)[:400] + ']') if more and not cond else '')
    )
    if not cond:
        fails.append(name)


VN = timezone(timedelta(hours=7))
TODAY = datetime(2026, 12, 17, 0, 0, tzinfo=VN)
Y, YY = TODAY - timedelta(days=1), TODAY - timedelta(days=2)

# ---- 1. picking the tool
specs = [
    {'fn': 'pos__create_order', 'schema': {'properties': {'phone': {'type': 'string'}}}},
    {
        'fn': 'pos__get_order',
        'schema': {'properties': {'order_id': {'type': 'string'}}, 'required': ['order_id']},
    },
    {
        'fn': 'pos__list_orders',
        'schema': {
            'properties': {
                'start_date': {'type': 'string', 'format': 'date'},
                'end_date': {'type': 'string', 'format': 'date'},
                'page_size': {'type': 'integer', 'maximum': 50},
                'page': {'type': 'integer'},
            }
        },
    },
]
tool, needs = ps.pick(specs, Y, TODAY)
check(
    'list tool chosen, never the create one',
    tool and tool['fn'] == 'pos__list_orders' and tool['ranged'],
    tool,
)
check(
    "date range in the schema's own shape, page capped by its maximum",
    tool
    and tool['args'] == {'start_date': '2026-12-16', 'end_date': '2026-12-16', 'page_size': 50},
    tool and tool['args'],
)
only_get = [specs[1]]
tool, needs = ps.pick(only_get, Y, TODAY)
check(
    'a tool needing an order id is not used, and named',
    tool is None and needs == ['pos__get_order.order_id'],
    needs,
)
check('no order tool at all', ps.pick([{'fn': 'calendar__list_events'}], Y, TODAY) == (None, []))

args, ranged, missing = ps.plan(
    {
        'properties': {
            'created_at_min': {'type': 'string'},
            'created_at_max': {'type': 'string'},
            'limit': {'type': 'integer'},
        }
    },
    Y,
    TODAY,
)
check(
    "date and time range with the shop's offset",
    ranged
    and args['created_at_min'] == '2026-12-16T00:00:00+07:00'
    and args['created_at_max'] == '2026-12-16T23:59:59+07:00'
    and args['limit'] == 100,
    args,
)
args, ranged, _ = ps.plan(
    {
        'properties': {
            'from': {'type': 'integer'},
            'to': {'type': 'integer'},
            'after': {'type': 'string'},
        }
    },
    Y,
    TODAY,
)
check(
    "epoch seconds; a bare 'after' cursor is left alone",
    ranged and args == {'from': int(Y.timestamp()), 'to': int(TODAY.timestamp()) - 1},
    args,
)
args, ranged, _ = ps.plan(
    {'properties': {'updated_from': {'type': 'string'}, 'status': {'type': 'string'}}}, Y, TODAY
)
check("an 'updated' date is not the order date", not ranged and args == {}, args)

# ---- 2. counting
check(
    'money in common forms',
    ps.money(450000) == 450000
    and ps.money('450.000đ') == 450000
    and ps.money('1,200,000 VND') == 1200000
    and ps.money('99.50') == 99.5
    and ps.money('abc') is None,
)
answer = {
    'data': [
        {
            'id': 1,
            'inserted_at': '2026-12-16T09:15:00',
            'total_price': 300000,
            'status_name': 'Đã giao',
        },
        {
            'id': 2,
            'inserted_at': '2026-12-16T21:00:00+07:00',
            'total_price': '250.000',
            'status': 'new',
        },
        {
            'id': 3,
            'inserted_at': '2026-12-16T10:00:00',
            'total_price': 999000,
            'status_name': 'Đã huỷ',
        },
        {'id': 4, 'inserted_at': '2026-12-15T23:30:00', 'total_price': 111000},
        {'id': 5, 'created_at': '2026-12-16T02:00:00Z', 'status': 'confirmed'},
    ],
    'total_entries': 5,
}
d = ps.tally(json.dumps(answer), Y, TODAY, True, 100)
check(
    'yesterday: 3 orders, 550.000, one without a total, one cancelled, one from the day before left out',
    d['ok']
    and d['orders'] == 3
    and d['revenue'] == 550000
    and d['no_total'] == 1
    and d['cancelled'] == 1
    and not d['partial'],
    d,
)
d = ps.tally(
    json.dumps(
        {'orders': [{'id': i, 'created_at': '2026-12-16T08:00:00', 'total': 1} for i in range(50)]}
    ),
    Y,
    TODAY,
    True,
    50,
)
check("a full page says 'at least'", d['ok'] and d['orders'] == 50 and d['partial'], d)
d = ps.tally(
    json.dumps({'data': [{'id': 1, 'total': 5}], 'total_entries': 30}), Y, TODAY, True, 100
)
check("a total count above the page says 'at least'", d['ok'] and d['partial'], d)
d = ps.tally(json.dumps({'data': [{'id': 1, 'total': 5}]}), Y, TODAY, False, 100)
check(
    'undated orders without a date filter: refuse, not guess',
    not d['ok'] and d['error'] == 'no_dates',
    d,
)
d = ps.tally('ERROR: token expired', Y, TODAY, True, 100)
check('a POS error is passed on', not d['ok'] and 'token expired' in d['error'], d)
d = ps.tally(json.dumps({'success': False, 'message': 'shop_id is invalid'}), Y, TODAY, True, 100)
check('a POS refusal gives its own words', not d['ok'] and d['error'] == 'shop_id is invalid', d)

# ---- 3. read_days with a fake POS
calls = []


async def fake_call(name, args):
    calls.append((name, dict(args)))
    if args.get('start_date') == '2026-12-16':
        return json.dumps(answer)
    return json.dumps(
        {'data': [{'id': 9, 'inserted_at': '2026-12-15T12:00:00', 'total_price': 400000}]}
    )


r = asyncio.run(ps.read_days(specs, fake_call, [(YY, Y), (Y, TODAY)]))
check(
    'one call per day when the tool filters by date',
    len(calls) == 2 and all(c[0] == 'pos__list_orders' for c in calls),
    calls,
)
check(
    'both days counted', r['ok'] and r['days'][0]['orders'] == 1 and r['days'][1]['orders'] == 3, r
)

calls.clear()
nodate = [{'fn': 'shop_search_orders', 'schema': {'properties': {'limit': {'type': 'integer'}}}}]


async def recent(name, args):
    calls.append((name, dict(args)))
    return json.dumps(
        {
            'orders': [
                {'id': 1, 'created_at': '2026-12-16T09:00:00+07:00', 'total': 100000},
                {'id': 2, 'created_at': '2026-12-15T09:00:00+07:00', 'total': 50000},
                {'id': 3, 'created_at': '2026-12-14T09:00:00+07:00', 'total': 70000},
            ]
        }
    )


r = asyncio.run(ps.read_days(nodate, recent, [(YY, Y), (Y, TODAY)]))
check(
    "no date filter: one call, split by the orders' own dates",
    len(calls) == 1
    and r['ok']
    and r['days'][1]['revenue'] == 100000
    and r['days'][0]['revenue'] == 50000,
    r,
)


async def broken(name, args):
    raise RuntimeError('connection refused')


r = asyncio.run(ps.read_days(specs, broken, [(YY, Y), (Y, TODAY)]))
check('a broken call is an error, not zero', not r['ok'] and 'connection refused' in r['error'], r)

# ---- 4. the report
st = mr.settings()
check('POS sales off by default', st['pos'] is False, st)
st = mr.save(pos=True)
check(
    'POS box saved, the rest kept',
    st['pos'] is True and st['on'] is False and st['at'] == '07:00',
    st,
)

sent = []


async def fake_notify(text, day):
    sent.append(text)


async def specs_fn():
    return specs


mr.wire(notify=fake_notify, needs_you=lambda: 0, pos_specs=specs_fn, pos_call=fake_call)
NOW = datetime(2026, 12, 17, 7, 5, tzinfo=VN)
r = asyncio.run(mr.send_now(NOW))
text = r['text']
check(
    "report has yesterday's POS orders and revenue against the day before",
    r['ok']
    and 'Bán hàng hôm qua (POS):' in text
    and 'Đơn: 3 (hôm kia 1, +200%)' in text
    and 'Doanh thu: 550.000 (hôm kia 400.000, +38%)' in text,
    text,
)
check(
    'orders without a total and cancelled ones are said',
    '1 đơn không ghi tổng tiền' in text and '1 đơn huỷ hoặc hoàn' in text,
    text,
)
check('inbox lines still there', 'Khách nhắn:' in text, text)
check('no em dash', '\u2014' not in text)


async def no_specs():
    return [{'fn': 'calendar__list_events', 'schema': {}}]


mr.wire(pos_specs=no_specs)
text = asyncio.run(mr.send_now(NOW))['text']
check(
    'no POS tool: one plain line, report still sent',
    'Bán hàng (POS): chưa đọc được' in text and 'Khách nhắn:' in text,
    text,
)
mr.wire(pos_specs=specs_fn, pos_call=broken)
text = asyncio.run(mr.send_now(NOW))['text']
check(
    'POS error: the reason, no number',
    'POS trả lỗi' in text and 'connection refused' in text and 'Doanh thu' not in text,
    text,
)
mr.save(pos=False)
text = asyncio.run(mr.send_now(NOW))['text']
check('box off: the POS is not read', 'POS' not in text, text)


def src(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as f:
        return f.read()


routes = src('server/routes/conversations.py')
check('route keeps the POS box', "pos: str = Form('')" in routes and "'pos': st['pos']" in routes)
main = src('server/main.py')
check(
    'startup reads the POS at the read-only level only',
    'pos_specs=lambda: _webhook_list_tools("", "suggest")' in main
    and 'pos_call=lambda name, args: _webhook_call_tool("", "suggest", name, args)' in main,
)
js = src('dashboard/inbox-stats.js')
check(
    'Stats tab box, explained behind (i)',
    'st-mr-pos-cb' in js and 't("ib.mr_pos_info")' in js and 'pos:' in js,
)
VI = json.loads(src('dashboard/i18n/vi.json'))
EN = json.loads(src('dashboard/i18n/en.json'))
keys = ['ib.st_mr_pos', 'ib.st_mr_pos_on', 'ib.st_mr_pos_off', 'ib.mr_pos_info']
check('both languages', all(k in VI and k in EN for k in keys), keys)
check('short labels stay short', all(len(VI[k]) < 100 and len(EN[k]) < 100 for k in keys[:3]))
check('no em dash in the strings', all('\u2014' not in VI[k] + EN[k] for k in keys))

print()
if fails:
    print(f'{len(fails)} FAIL: ' + ', '.join(fails))
    sys.exit(1)
print('all ok')
