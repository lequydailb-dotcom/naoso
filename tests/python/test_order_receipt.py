"""An order a bot placed in a POS during a chat lands in the customer's profile, and nothing else does.

    python tests/run.py order_receipt      (no network: fake MCP, fake engine)

Radar weapon 1, part B: the profile said "Đã mua" from the chat text alone, so "I'll take two" read the same as an
order that exists. Guarded here:
  1. `order_receipt`: a tool is an order-creating one by the words of its name; an outcome counts only when the POS
     answered with an order id (an error, `success: false` or an answer without an id records nothing); the order id is
     not an API status code; the items come from the tool's arguments.
  2. Through the hub (`add_order_receipts`): the tool's result reaches the model unchanged; a record is kept only in a
     bot's turn.
  3. `customer_profile.with_orders`: one dated line per order, the same order never twice, the newest five kept, the
     owner's lines never cut. The writer's prompt tells the model to keep those lines word for word.
  4. A bot turn that placed an order writes it into the profile of that private chat.

Part C: orders bought elsewhere (at the counter, another channel) that the bot LOOKED UP in the POS:
  5. `is_order_lookup_tool` / `found_orders`: a list/search/get-order tool; only orders with an id AND a phone count.
  6. `own_orders`: a looked-up order reaches the profile only when its phone is the customer's own (the chat's phone or
     one written in the profile), compared on the last nine digits. A stranger's order in the same answer never does.
  7. A bot turn that searched orders writes the customer's own as "Đơn trên POS" lines with the day the order was made.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-order-receipt-')
os.environ.pop('NAOTA_CUSTOMER_PROFILE', None)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_runtime  # noqa: E402
import chatbot_store  # noqa: E402
import conversations  # noqa: E402
import customer_profile as cp  # noqa: E402
import mcp_hub  # noqa: E402
import order_receipt  # noqa: E402
import tool_result_shaper  # noqa: E402
import turn_context  # noqa: E402

fails = []


def check(name, cond, more=''):
    print(
        ('ok   ' if cond else 'FAIL ')
        + name
        + (('  [' + str(more)[:400] + ']') if more and not cond else '')
    )
    if not cond:
        fails.append(name)


# ============================================================
# 1. Which tools, which outcomes
# ============================================================
check(
    'order-creating tools are known by the words of their name',
    all(
        order_receipt.is_order_tool(n)
        for n in (
            'create_order',
            'pos_create_order',
            'createOrder',
            'orders_add',
            'place_order',
            'create_invoice',
        )
    )
    and not any(
        order_receipt.is_order_tool(n)
        for n in (
            'get_order',
            'list_orders',
            'update_order_status',
            'create_draft_order',
            'add_order_note',
            'cancel_order',
            'create_customer',
            'add_to_cart',
            'search_orders',
        )
    ),
)
ARGS = {
    'bill_phone_number': '0901234567',
    'items': [
        {'product_name': 'Áo khoác', 'quantity': 2},
        {'name': 'Mũ len', 'qty': 1},
        {'name': 'Tất', 'quantity': 3},
        {'name': 'Khăn', 'quantity': 1},
    ],
}
o = order_receipt.outcome(
    ARGS, '{"success": true, "data": {"id": "DH1024", "total_price": 450000}}'
)
check(
    'an order id and a total from a POS answer',
    o['ok'] and o['order_id'] == 'DH1024' and o['total'] == '450.000',
    o,
)
check(
    'the items come from the arguments, three named and the rest as ...',
    o['items'] == '2 x Áo khoác, 1 x Mũ len, 3 x Tất, ...',
    o['items'],
)
o = order_receipt.outcome({}, '{"code": 200, "data": {"id": 778, "total": "120.000đ"}}')
check(
    'an API status code is not the order id',
    o['ok'] and o['order_id'] == '778' and o['total'] == '120.000đ',
    o,
)
o = order_receipt.outcome({}, '{"order": {"order_code": "SO-9"}, "id": 5}')
check('an order-named id wins over a plain id', o['order_id'] == 'SO-9', o)
for bad, why in (
    ('ERROR: hết hàng', 'an error'),
    ('{"success": false, "error": "out of stock"}', 'success: false'),
    ('{"errors": ["phone invalid"]}', 'an errors list'),
    ('{"success": true}', 'no order id'),
    ('Order queued', 'plain text'),
    ('', 'nothing'),
):
    check(f'{why} records no order', not order_receipt.outcome(ARGS, bad)['ok'])

# ============================================================
# 2. Through the hub
# ============================================================
CONN = {'id': 'pos-1', 'label': 'POS', 'connector_id': 'pos', 'perm': 'full'}
RESULT = {'v': '{"success": true, "data": {"id": "DH1024", "total_price": 450000}}'}


async def pos_create(args):
    return RESULT['v']


LOOKUP = {'v': '{"orders": [{"id": "DH1"}]}'}


async def pos_read(args):
    return LOOKUP['v']


def hub_route():
    route = {
        'pos__create_order': {
            'call': pos_create,
            'conn': dict(CONN),
            'tool': 'create_order',
            'effect': 'danger',
        },
        'pos__list_orders': {
            'call': pos_read,
            'conn': dict(CONN),
            'tool': 'list_orders',
            'effect': 'read',
        },
    }
    return mcp_hub.add_order_receipts(route)


route = hub_route()


async def in_turn(fn, args, bot_id='bot-x', chat_id='c1'):
    tok = turn_context.bind({'bot_id': bot_id, 'chat_id': chat_id, 'kenh': 'zalo_personal'})
    try:
        with tool_result_shaper.for_model():
            return await route[fn]['call'](args)
    finally:
        turn_context.reset(tok)


t0 = time.time()
res = asyncio.run(in_turn('pos__create_order', ARGS))
check('the model reads the POS answer unchanged', res == RESULT['v'], res)
got = order_receipt.take('bot-x', 'c1', t0)
check(
    "a bot turn's order is kept for that turn",
    [(g['order_id'], g['total']) for g in got] == [('DH1024', '450.000')],
    got,
)
check('...and used once', order_receipt.take('bot-x', 'c1', t0) == [])
asyncio.run(route['pos__create_order']['call'](ARGS))
check(
    "outside a bot's turn nothing is kept",
    order_receipt.take('', '', t0) == [] and not order_receipt._kept,
)
asyncio.run(in_turn('pos__list_orders', {}))
check('an order lookup without a phone keeps nothing', not order_receipt._kept)

# ============================================================
# 3. The lines in the profile
# ============================================================
day = time.strftime('%d/%m/%Y', time.localtime(1765000000))
order = {'at': 1765000000, 'order_id': 'DH1024', 'items': '2 x Áo khoác', 'total': '450.000'}
note = 'Tên và cách xưng hô: Lan; đối tượng được gọi là chị Lan (01/12/2026)'
out = cp.with_orders(note, [order])
check(
    "one dated line per order, under the owner's lines",
    out == note + f'\nĐơn đã tạo trên POS: mã DH1024, 2 x Áo khoác, tổng 450.000 ({day})',
    out,
)
check('the same order is never written twice', cp.with_orders(out, [order]) == out)
many = out
for i in range(7):
    many = cp.with_orders(
        many, [{'at': 1765000000 + i, 'order_id': f'N{i}', 'items': '', 'total': ''}]
    )
rows = [x for x in many.split('\n') if x.startswith(cp.ORDER_LABEL)]
check(
    "only the newest five order lines stay, the owner's line too",
    len(rows) == cp.MAX_ORDER_LINES
    and rows[-1].startswith(f'{cp.ORDER_LABEL}: mã N6 (')
    and many.startswith(note)
    and 'DH1024' not in many,
    many,
)
full = 'Ghi chú: ' + 'x' * (cp.MAX_PROFILE_CHARS - 20)
check('a profile with no room is left as it was', cp.with_orders(full, [order]) == full)
check(
    'an order without an id writes nothing',
    cp.with_orders(note, [{'order_id': ' ', 'items': 'a'}]) == note,
)
prompt = cp.build_prompt(out, ['[01/12/2026 10:00] Đối tượng: chào shop'], 'Lan')
check(
    'the writer is told to keep those lines word for word',
    'Đơn đã tạo trên POS:' in prompt and 'giữ nguyên từng chữ' in prompt,
)
check(
    'the bot is told those lines are confirmed orders',
    'Đơn đã tạo trên POS' in chatbot_runtime._CUSTOMER_PROFILE,
)

# ============================================================
# 5. Part C: which tools read orders, which looked-up orders count
# ============================================================
check(
    'order-reading tools are told by their names',
    all(
        order_receipt.is_order_lookup_tool(n)
        for n in (
            'list_orders',
            'search_orders',
            'getOrders',
            'orders_find',
            'get_order',
            'pos_get_order_history',
        )
    )
    and not any(
        order_receipt.is_order_lookup_tool(n)
        for n in (
            'create_order',
            'get_order_status',
            'count_orders',
            'list_order_items',
            'list_products',
            'get_customer',
        )
    ),
)
FOUND = (
    '{"success": true, "data": [{"id": "Q7", "bill_phone_number": "0912 345 678", "total_price": 200000,'
    ' "inserted_at": "2026-11-02T09:00:00", "items": [{"name": "Mũ len", "quantity": 1}]},'
    ' {"id": "Q8", "customer": {"phone": "+84 987 654 321"}, "total": 90000},'
    ' {"id": "Q9", "total": 50000}]}'
)
f = order_receipt.found_orders(FOUND)
check(
    'looked-up orders need an id and a phone (Q9 has no phone)',
    [o['order_id'] for o in f] == ['Q7', 'Q8'],
    f,
)
check(
    '...with total, items, phone and the day the order was made',
    f[0]['total'] == '200.000'
    and f[0]['items'] == '1 x Mũ len'
    and f[0]['phone'] == '0912 345 678'
    and time.strftime('%d/%m/%Y', time.localtime(f[0]['at'])) == '02/11/2026',
    f,
)
check('a nested customer phone is found', f[1]['phone'] == '+84 987 654 321', f)
check(
    'an error or a refusal finds nothing',
    order_receipt.found_orders('ERROR: timeout') == []
    and order_receipt.found_orders(
        '{"success": false, "data": [{"id": "Q7", "phone": "0912345678"}]}'
    )
    == [],
)
check(
    'one order (not a list) is found too',
    [
        o['order_id']
        for o in order_receipt.found_orders(
            '{"code": 200, "data": {"id": 5, "phone": "0912345678"}}'
        )
    ]
    == ['5'],
)
check(
    'the phone is compared on its last nine digits',
    order_receipt.phone_key('+84 912 345 678')
    == order_receipt.phone_key('0912.345.678')
    == '912345678'
    and order_receipt.phone_key('12345') == '',
)

LOOKUP['v'] = FOUND
t1 = time.time()
res = asyncio.run(in_turn('pos__list_orders', {'phone': '0912345678'}))
check('the model reads the lookup answer unchanged', res == FOUND)
got = order_receipt.take('bot-x', 'c1', t1)
check(
    "a bot turn's lookup keeps the orders that carry a phone",
    [(g['order_id'], g['kind']) for g in got] == [('Q7', 'found'), ('Q8', 'found')],
    got,
)
asyncio.run(route['pos__list_orders']['call']({}))
check(
    "outside a bot's turn a lookup keeps nothing",
    order_receipt.take('', '', t1) == [] and not order_receipt._kept,
)

# ============================================================
# 6. Only the customer's own looked-up orders
# ============================================================
mine = cp.own_orders(got + [order], ['0912345678'])
check(
    "a stranger's order is dropped, the bot's own placed order stays",
    [o['order_id'] for o in mine] == ['Q7', 'DH1024'],
    mine,
)
check('no known phone: no looked-up order', [o['order_id'] for o in cp.own_orders(got, [])] == [])
check(
    'phones in the profile count, order lines do not',
    cp.note_phones(
        'Số điện thoại: 0987 654 321 (01/12/2026)\nĐơn trên POS: mã X, 0912345678 (01/12/2026)'
    )
    == ['0987654321'],
)
out2 = cp.with_orders(note, [got[0]])
check(
    'a looked-up order gets its own label and the day it was made',
    out2 == note + '\nĐơn trên POS: mã Q7, 1 x Mũ len, tổng 200.000 (02/11/2026)',
    out2,
)
check(
    'an order already written under either label is never written again',
    cp.with_orders(out2, [dict(got[0], kind='created')]) == out2,
)
prompt = cp.build_prompt(out2, ['[01/12/2026 10:00] Đối tượng: chào shop'], 'Lan')
check('the writer keeps looked-up order lines word for word too', '"Đơn trên POS:"' in prompt)
check(
    'the bot is told what a looked-up order line is',
    'Đơn trên POS' in chatbot_runtime._CUSTOMER_PROFILE.replace('Đơn đã tạo trên POS', ''),
)

# ============================================================
# 4. A bot turn that places an order
# ============================================================
BRAIN = Path(tempfile.mkdtemp(prefix='brain-order-receipt-'))


ENGINE_TOOL = {'v': 'pos__create_order'}


async def bot_engine(text, meta, progress, channel=None, bot=None):
    turn = turn_context.from_meta(channel, meta, la_chu=False)
    turn['bot_id'] = str(bot['id'])
    tok = turn_context.bind(turn)
    try:
        with tool_result_shaper.for_model():
            await route[ENGINE_TOOL['v']]['call'](ARGS)
    finally:
        turn_context.reset(tok)
    return {'text': 'Dạ em đã lên đơn DH1024 cho chị ạ.', 'files': []}


chatbot_runtime.wire(
    answer=bot_engine,
    brain_root=lambda b: str(BRAIN),
    read_agent=lambda br, slug: ({'name': 'Vân Anh', 'role': 'CSKH'}, 'Trả lời ngắn.'),
    session_probe=lambda key: ('sid', 0),
    session_undo=lambda key, keep: None,
)
bid, err = chatbot_store.create_bot(
    {
        'name': 'Vân Anh',
        'agent_slug': 'cskh',
        'brain': 'b',
        'muc_quyen': 'full',
        'audience': 'all',
        'xac_nhan_rui_ro': True,
    }
)
check('(setup) bot created', bool(bid) and not err, err)
conversations.ghi_su_kien(
    {
        'channel': 'zalo_personal',
        'account_id': 'zl-1',
        'account_name': 'Shop',
        'bot_id': bid,
        'external_chat_id': 'cust-1',
        'chat_type': 'private',
        'sender_type': 'customer',
        'sender_id': 'cust-1',
        'sender_name': 'Lan',
        'message_type': 'text',
        'text': 'Chị lấy 2 áo khoác nhé',
        'external_message_id': 'm1',
        'created_at': time.time(),
    }
)
cid = conversations.conversation_id_of('zalo_personal', 'zl-1', 'cust-1')
check('(setup) the chat exists', bool(cid))
answer = chatbot_runtime._make_answer_fn(bid)
meta = {
    'chat_id': 'cust-1',
    'chat_type': 'private',
    'user_id': 'cust-1',
    'user_name': 'Lan',
    'message_id': 'm1',
    'account_id': 'zl-1',
    'platform': 'zalo_personal',
    '_kenh': 'zalo_personal',
}
r = asyncio.run(answer('Chị lấy 2 áo khoác nhé', meta))
check('the reply goes out', 'DH1024' in (r.get('text') or ''), r)
st = conversations.profile_read(cid) or {}
check(
    "the order is in the customer's profile",
    'Đơn đã tạo trên POS: mã DH1024, 2 x Áo khoác, 1 x Mũ len, 3 x Tất, ..., tổng 450.000'
    in st.get('note', ''),
    st,
)
check("the profile's read mark did not move", st.get('upto') == 0, st)
check(
    'a group chat gets nothing',
    chatbot_runtime.keep_turn_orders(
        {'accounts': ['zl-1']},
        {'chat_id': 'g1', 'chat_type': 'group', '_kenh': 'zalo_personal', 'account_id': 'zl-1'},
        [order],
    )
    is False,
)

# ============================================================
# 7. A bot turn that looked up the customer's orders
# ============================================================
ENGINE_TOOL['v'] = 'pos__list_orders'
r = asyncio.run(answer('Chị lấy 2 áo khoác nhé', meta))
st = conversations.profile_read(cid) or {}
check(
    'no phone known for this customer: no looked-up order is written',
    'Đơn trên POS' not in st.get('note', ''),
    st,
)
conversations.ghi_su_kien(
    {
        'channel': 'zalo_personal',
        'account_id': 'zl-1',
        'account_name': 'Shop',
        'bot_id': bid,
        'external_chat_id': 'cust-1',
        'chat_type': 'private',
        'sender_type': 'customer',
        'sender_id': 'cust-1',
        'sender_name': 'Lan',
        'message_type': 'text',
        'text': 'Số chị 0912345678 nhé',
        'external_message_id': 'm2',
        'created_at': time.time(),
    }
)
check(
    "(setup) the chat knows the customer's phone",
    '0912345678' in ((conversations.profile_read(cid) or {}).get('phones') or []),
)
meta2 = dict(meta, message_id='m2')
r = asyncio.run(answer('Số chị 0912345678 nhé', meta2))
st = conversations.profile_read(cid) or {}
check(
    "the customer's own looked-up order is in the profile",
    'Đơn trên POS: mã Q7, 1 x Mũ len, tổng 200.000 (02/11/2026)' in st.get('note', ''),
    st,
)
check("a stranger's order from the same answer is not", 'Q8' not in st.get('note', ''), st)

print()
if fails:
    print(f'{len(fails)} FAILED')
    sys.exit(1)
print('all ok')
