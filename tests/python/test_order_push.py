"""An approved draft order goes to the POS only when the owner sends it, in the POS's own shape, and only once.

    python tests/run.py order_push      (no network: fake POS tools)

Radar weapon 2, part B. Guarded here:
  1. `pos_tools`: only order-creating tools are offered (create_order yes; list_orders, create_draft_order no).
  2. `build_args`: the draft fills the tool's own field names (flat, nested customer/shipping blocks, items with
     quantity, items as plain strings); a required field the draft cannot fill (a product id, a province id) is named
     and nothing is filled with a guess; a schema with no items field cannot take the order; an enum is respected.
  3. `preview` / `push`: a draft that is not approved is refused; the push sends the stored draft (not what a page
     says), keeps the POS order id on the draft, writes "Đơn đã tạo trên POS" in the customer's profile, and refuses a
     second push; a refusal is kept as "refused", an answer with no order id or a broken call as "unsure".
  4. The route answers pos_preview / pos_push, and says "no POS" when nothing is wired.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-order-push-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations  # noqa: E402
import order_draft  # noqa: E402
import order_push  # noqa: E402

fails = []


def check(name, cond, more=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (('  [' + str(more)[:400] + ']') if more and not cond else '')
    )
    if not cond:
        fails.append(name)


def say(chat, who, text, n, account='zl-1', channel='zalo_personal'):
    conversations.ghi_su_kien(
        {
            'channel': channel,
            'account_id': account,
            'account_name': 'Shop',
            'external_chat_id': chat,
            'chat_type': 'private',
            'sender_type': who,
            'sender_id': chat if who == 'customer' else 'shop',
            'sender_name': 'Lan',
            'message_type': 'text',
            'text': text,
            'external_message_id': f'{chat}-{n}',
            'created_at': time.time() + n,
        }
    )
    return conversations.conversation_id_of(channel, account, chat)


DRAFT = {
    'fields': {
        'name': {'value': 'Lan'},
        'phone': {'value': '0912345678'},
        'address': {'value': '12 Lý Thường Kiệt, Q.10'},
        'note': {'value': 'Giao giờ hành chính'},
    },
    'items': [{'name': 'Áo khoác len size M', 'qty': 2}, {'name': 'Mũ len đen', 'qty': 1}],
}

FLAT = {
    'type': 'object',
    'properties': {
        'customer_name': {'type': 'string'},
        'bill_phone_number': {'type': 'string'},
        'shipping_address': {'type': 'string'},
        'note': {'type': 'string'},
        'email_address': {'type': 'string'},
        'items': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {'product_name': {'type': 'string'}, 'quantity': {'type': 'integer'}},
                'required': ['product_name', 'quantity'],
            },
        },
    },
    'required': ['customer_name', 'items'],
}

NESTED = {
    'type': 'object',
    'properties': {
        'customer': {
            'type': 'object',
            'properties': {'full_name': {'type': 'string'}, 'phone': {'type': 'string'}},
        },
        'shipping': {
            'type': 'object',
            'properties': {'address': {'type': 'string'}, 'receiver_phone': {'type': 'string'}},
        },
        'line_items': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {'title': {'type': 'string'}, 'qty': {'type': 'number'}},
            },
        },
    },
}

NEEDS_IDS = {
    'type': 'object',
    'properties': {
        'bill_full_name': {'type': 'string'},
        'province_id': {'type': 'string'},
        'items': {
            'type': 'array',
            'items': {
                'type': 'object',
                'properties': {'variation_id': {'type': 'string'}, 'quantity': {'type': 'integer'}},
                'required': ['variation_id', 'quantity'],
            },
        },
    },
    'required': ['bill_full_name', 'province_id', 'items'],
}

# ============================================================
# 1. Which tools
# ============================================================
specs = [
    {'fn': 'pos__create_order', 'schema': FLAT},
    {'fn': 'pos__list_orders', 'schema': {}},
    {'fn': 'pos__create_draft_order', 'schema': FLAT},
    {'fn': 'zalo_send_message', 'schema': {}},
    {'fn': 'shop__ordersAdd', 'schema': NESTED},
]
names = [t['fn'] for t in order_push.pos_tools(specs)]
check(
    'only order-creating tools are offered',
    names == ['pos__create_order', 'shop__ordersAdd'],
    names,
)

# ============================================================
# 2. Mapping
# ============================================================
args, missing = order_push.build_args(DRAFT, FLAT)
check(
    "flat schema: every draft field lands on the POS's own names",
    args
    == {
        'customer_name': 'Lan',
        'bill_phone_number': '0912345678',
        'shipping_address': '12 Lý Thường Kiệt, Q.10',
        'note': 'Giao giờ hành chính',
        'items': [
            {'product_name': 'Áo khoác len size M', 'quantity': 2},
            {'product_name': 'Mũ len đen', 'quantity': 1},
        ],
    }
    and missing == [],
    (args, missing),
)
check(
    'an email address field is never filled with the delivery address',
    'email_address' not in args,
    args,
)

args, missing = order_push.build_args(DRAFT, NESTED)
check(
    'nested customer and shipping blocks are filled',
    args.get('customer') == {'full_name': 'Lan', 'phone': '0912345678'}
    and args.get('shipping')
    == {'address': '12 Lý Thường Kiệt, Q.10', 'receiver_phone': '0912345678'}
    and args.get('line_items')
    == [{'title': 'Áo khoác len size M', 'qty': 2}, {'title': 'Mũ len đen', 'qty': 1}]
    and missing == [],
    (args, missing),
)

args, missing = order_push.build_args(DRAFT, NEEDS_IDS)
check(
    'required ids the draft cannot fill are named, never guessed',
    'province_id' in missing
    and 'items[].variation_id' in missing
    and 'province_id' not in args
    and all('variation_id' not in r for r in args.get('items', [])),
    (args, missing),
)

args, missing = order_push.build_args(
    DRAFT, {'type': 'object', 'properties': {'customer_name': {'type': 'string'}}}
)
check('a schema with no items field cannot take the order', missing[:1] == ['items'], missing)

args, _ = order_push.build_args(
    DRAFT,
    {'type': 'object', 'properties': {'products': {'type': 'array', 'items': {'type': 'string'}}}},
)
check(
    "items as plain strings read '2 x name'",
    args.get('products') == ['2 x Áo khoác len size M', '1 x Mũ len đen'],
    args,
)

args, _ = order_push.build_args(
    DRAFT,
    {
        'type': 'object',
        'properties': {
            'note': {'type': 'string', 'enum': ['COD', 'BANK']},
            'items': {
                'type': 'array',
                'items': {
                    'type': 'object',
                    'properties': {'name': {'type': 'string'}, 'quantity': {'type': 'string'}},
                },
            },
        },
    },
)
check("a value outside the schema's enum is left out", 'note' not in args, args)
check(
    'a quantity the schema types as text is sent as text', args['items'][0]['quantity'] == '2', args
)

rows = order_push.rows_of({'customer': {'name': 'Lan'}, 'items': [{'name': 'Áo', 'quantity': 2}]})
check(
    'preview rows are flat key/value pairs',
    rows
    == [
        {'key': 'customer.name', 'value': 'Lan'},
        {'key': 'items[1].name', 'value': 'Áo'},
        {'key': 'items[1].quantity', 'value': '2'},
    ],
    rows,
)

# ============================================================
# 3. preview / push
# ============================================================
cid = say('cust-1', 'customer', 'Chị lấy 2 áo khoác len size M, số chị 0912 345 678', 1)
conversations.set_order_draft(cid, dict(DRAFT, status='draft', made_at=time.time()))
r = order_push.preview(cid, specs)
check('a draft that is not approved is not sent', r == {'ok': False, 'code': 'not_approved'}, r)
check('a chat with no draft says so', order_push.preview(999999, specs).get('code') == 'not_found')

order_draft.approve(cid, {})
r = order_push.preview(cid, specs)
check(
    'preview names the tools and shows the rows',
    r.get('ok')
    and r['tools'] == ['pos__create_order', 'shop__ordersAdd']
    and r['tool'] == 'pos__create_order'
    and {'key': 'customer_name', 'value': 'Lan'} in r['rows']
    and r['missing'] == [],
    r,
)
check(
    'preview with no order tool says no POS',
    order_push.preview(cid, [specs[1]]).get('code') == 'no_pos',
)
check(
    'preview of an unknown tool is refused',
    order_push.preview(cid, specs, 'pos__delete_all').get('code') == 'no_tool',
)

calls = []


async def pos_ok(name, args):
    calls.append((name, args))
    return json.dumps(
        {'success': True, 'data': {'id': 88, 'order_code': 'DH1001', 'total_price': 450000}}
    )


r = asyncio.run(order_push.push(cid, [{'fn': 'pos__x_create_order', 'schema': NEEDS_IDS}], pos_ok))
check(
    'a push with required fields missing calls nothing', r.get('code') == 'missing' and not calls, r
)

r = asyncio.run(order_push.push(cid, specs, pos_ok))
check(
    'the push sends the stored draft to the POS tool',
    r.get('ok')
    and r['order_id'] == 'DH1001'
    and len(calls) == 1
    and calls[0][0] == 'pos__create_order'
    and calls[0][1]['customer_name'] == 'Lan',
    (r, calls),
)
dr = order_draft.draft_of(conversations.chi_tiet(cid)) or {}
check(
    'the POS order id is kept on the draft',
    dr.get('status') == 'pushed'
    and (dr.get('pos') or {}).get('order_id') == 'DH1001'
    and (dr.get('pos') or {}).get('total') == '450.000',
    dr,
)
note = (conversations.profile_read(cid) or {}).get('note') or ''
check(
    "the order goes into the customer's profile",
    'Đơn đã tạo trên POS: mã DH1001' in note and '2 x Áo khoác len size M' in note,
    note,
)
r = asyncio.run(order_push.push(cid, specs, pos_ok))
check('the same draft is never pushed twice', r.get('code') == 'already' and len(calls) == 1, r)

cid2 = say('cust-2', 'customer', 'Lấy 1 mũ len đen', 1)
conversations.set_order_draft(cid2, dict(DRAFT, status='draft', made_at=time.time()))
order_draft.approve(cid2, {})


async def pos_no(name, args):
    return json.dumps({'success': False, 'message': 'Thiếu tỉnh thành'})


r = asyncio.run(order_push.push(cid2, specs, pos_no))
dr = order_draft.draft_of(conversations.chi_tiet(cid2)) or {}
check(
    'a POS refusal is told and kept as refused',
    r.get('code') == 'refused'
    and 'Thiếu tỉnh thành' in r.get('detail', '')
    and (dr.get('pos_try') or {}).get('result') == 'refused'
    and dr.get('status') == 'approved',
    (r, dr),
)


async def pos_no_id(name, args):
    return json.dumps({'success': True, 'message': 'queued'})


r = asyncio.run(order_push.push(cid2, specs, pos_no_id))
check('an answer without an order id is unsure, never success', r.get('code') == 'unsure', r)


async def pos_broken(name, args):
    raise RuntimeError('socket closed')


r = asyncio.run(order_push.push(cid2, specs, pos_broken))
check('a call that broke is unsure (it may have acted)', r.get('code') == 'unsure', r)
check(
    'a hub refusal before the call is a refusal',
    order_push._refused('ERROR: tool bị chặn ở mức này'),
)
check(
    "a hub 'call broke' error is not a refusal",
    not order_push._refused('ERROR: gọi tool lỗi: timeout'),
)

# ============================================================
# 4. Route
# ============================================================
try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routes.conversations as conv_routes
except Exception as e:  # noqa: BLE001
    print('skip route checks:', e)
else:

    async def specs_of(brain):
        return specs

    async def call_of(brain, name, args):
        return await pos_ok(name, args)

    app = FastAPI()
    deps = conv_routes.ConversationsDeps(
        bot_status=lambda b: {}, pos_specs=specs_of, pos_call=call_of
    )
    conv_routes.register(app, deps)
    cl = TestClient(app)
    rr = cl.post(f'/conversations/{cid2}/order-draft', data={'action': 'pos_preview'})
    check(
        'route pos_preview answers the rows',
        rr.status_code == 200 and rr.json().get('tool') == 'pos__create_order',
        rr.text,
    )
    rr = cl.post(
        f'/conversations/{cid2}/order-draft', data={'action': 'pos_push', 'tool': 'shop__ordersAdd'}
    )
    body = rr.json()
    check(
        'route pos_push sends to the chosen tool',
        rr.status_code == 200
        and body.get('order_id') == 'DH1001'
        and body['conversation']['metadata']['order_draft']['pos']['tool'] == 'shop__ordersAdd',
        rr.text,
    )
    rr = cl.post(f'/conversations/{cid2}/order-draft', data={'action': 'pos_push'})
    check(
        'route refuses a second push',
        rr.status_code == 400 and rr.json().get('code') == 'already',
        rr.text,
    )
    deps.pos_specs = None
    rr = cl.post(f'/conversations/{cid}/order-draft', data={'action': 'pos_preview'})
    check(
        'route with nothing wired says no POS',
        rr.status_code == 400 and rr.json().get('code') == 'no_pos',
        rr.text,
    )

print()
if fails:
    print(f'{len(fails)} FAILED')
    sys.exit(1)
print('all ok')
